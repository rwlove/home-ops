#!/bin/bash
#
# Approve pending kubelet CSRs when kubelet-csr-approver isn't running
# (bring-up, or a join while it's down). Run from the repo root on the laptop.
# Prefer `just cluster approve-csrs`. Pass --dry-run to only print decisions.
#
# A blind `kubectl certificate approve` of every Pending CSR would also approve
# a request for O=system:masters (cluster-admin), or a kubelet-serving request
# that names the API server. The kubelet-serving signer uses the cluster CA,
# so that cert would be trusted by every client. So only these are approved:
#   - kubernetes.io/kubelet-serving from system:node:<node>, for an existing
#     Node: subject exactly CN=system:node:<node>, O=system:nodes; SANs only
#     DNS names equal to <node> and IPs equal to that Node's InternalIP (and
#     inside the approver's providerIpPrefixes); server-auth usages only.
#   - kubernetes.io/kube-apiserver-client-kubelet from system:node:<node> or
#     a bootstrap token: subject exactly CN=system:node:<node>,
#     O=system:nodes; no SANs; client-auth usages only.
# <node> must match the approver's providerRegex (read from its values.yaml,
# so the two can't drift). The CSR is parsed with python-cryptography plus a
# check that it carries at most one extension-request attribute, holding only
# a SAN extension, so a crafted request can't hide names from these checks.
# Anything else stays Pending and is listed with the reason.
set -euo pipefail

dry_run=false
case "$#:${1:-}" in
    0:) ;;
    1:--dry-run) dry_run=true ;;
    *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

values=kubernetes/apps/kube-system/kubelet-csr-approver/app/values.yaml
[ -f "$values" ] || { echo "run from the repo root ($values not found)" >&2; exit 1; }
regex=$(yq -r '.providerRegex' "$values")
prefixes=$(yq -r '.providerIpPrefixes // [] | join(",")' "$values")

# Fail loudly if the cluster can't be read: an empty list must never look
# like "nothing pending".
# Node names and InternalIPs only: full Node objects exceed the per-argument
# size limit. The CSR list goes to Python on stdin for the same reason.
csrs=$(kubectl get csr -o json)
nodes=$(kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{range .status.addresses[?(@.type=="InternalIP")]}{.address}{" "}{end}{"\n"}{end}')

read -r -d '' decide <<'PY' || true
import base64, ipaddress, json, re, sys
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import ExtensionOID, NameOID

regex, prefixes = re.compile(sys.argv[1]), [ipaddress.ip_network(p) for p in sys.argv[2].split(",") if p]
node_ips = {}
for line in sys.argv[3].splitlines():
    if line.strip():
        name, _, ips = line.partition("\t")
        node_ips[name] = set(ips.split())
csrs = json.load(sys.stdin)
EXT_REQ = bytes.fromhex("06092a864886f70d01090e")  # DER OID 1.2.840.113549.1.9.14
SERVING = {"digital signature", "key encipherment", "server auth"}
CLIENT = {"digital signature", "key encipherment", "client auth"}
DNS_OK = re.compile(r"[a-z0-9.-]+")
# Exactly one PEM block and nothing else. Go's pem.Decode (what the API server
# and controller-manager use) and cryptography's PEM reader disagree about
# junk around blocks and about which of several blocks counts, so this script
# decodes the one block itself: the DER checked here is the DER that gets signed.
PEM_ONE = re.compile(rb"-----BEGIN CERTIFICATE REQUEST-----\n([A-Za-z0-9+/=\n]+)-----END CERTIFICATE REQUEST-----\n?")

def tlv(b, i):
    tag, length = b[i], b[i + 1]
    i += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(b[i:i + n], "big")
        i += n
    return tag, i, i + length

def attribute_oids(der):
    # CertificationRequest -> CertificationRequestInfo -> [0] attributes.
    _, i, _ = tlv(der, 0)
    _, i, end = tlv(der, i)
    oids = []
    while i < end:
        tag, vs, ve = tlv(der, i)
        if tag == 0xA0:
            j = vs
            while j < ve:
                _, avs, ave = tlv(der, j)
                _, ovs, ove = tlv(der, avs)
                oids.append(der[avs:ove])
                j = ave
        i = ve
    return oids

def check(csr):
    spec = csr["spec"]
    signer, user, usages = spec["signerName"], spec["username"], set(spec.get("usages", []))
    try:
        pem = PEM_ONE.fullmatch(base64.b64decode(spec["request"], validate=True))
        if not pem:
            return "request is not exactly one PEM CERTIFICATE REQUEST block"
        der = base64.b64decode(pem.group(1).replace(b"\n", b""), validate=True)
        req = x509.load_der_x509_csr(der)
        if req.public_bytes(Encoding.DER) != der:
            return "request DER is not canonical"
    except Exception as e:
        return f"unparseable request ({type(e).__name__})"
    if not req.is_signature_valid:
        return "signature does not verify"
    oids = attribute_oids(der)
    if any(o != EXT_REQ for o in oids) or len(oids) > 1:
        return "unexpected CSR attributes (only one extension request allowed)"
    try:
        exts = list(req.extensions)
    except Exception as e:
        return f"unparseable extensions ({type(e).__name__})"
    if any(e.oid != ExtensionOID.SUBJECT_ALTERNATIVE_NAME for e in exts):
        return "extension other than subjectAltName requested"
    attrs = list(req.subject)
    cns = [a.value for a in attrs if a.oid == NameOID.COMMON_NAME]
    orgs = [a.value for a in attrs if a.oid == NameOID.ORGANIZATION_NAME]
    if len(attrs) != 2 or cns == [] or orgs != ["system:nodes"]:
        return f"subject must be exactly CN=system:node:<node>, O=system:nodes (got {req.subject.rfc4514_string()!r})"
    cn = cns[0]
    if not cn.startswith("system:node:"):
        return f"CN {cn!r} is not system:node:<name>"
    node = cn.removeprefix("system:node:")
    if not DNS_OK.fullmatch(node) or not regex.search(node):
        return f"node name {node!r} does not match providerRegex"
    san = exts[0].value if exts else None
    names = list(san) if san else []
    dns = [n.value for n in names if isinstance(n, x509.DNSName)]
    ips = [str(n.value) for n in names if isinstance(n, x509.IPAddress)]
    if len(dns) + len(ips) != len(names):
        return "SAN type other than DNS/IP"
    if signer == "kubernetes.io/kubelet-serving":
        if user != cn:
            return f"requester {user} is not {cn}"
        if not usages or not usages <= SERVING:
            return f"usages {sorted(usages)} not within server-auth usages"
        if node not in node_ips:
            return f"no Node named {node}"
        if not names:
            return "no SANs"
        for d in dns:
            if d != node:
                return f"DNS SAN {d!r} is not {node}"
        for ip in ips:
            if ip not in node_ips[node]:
                return f"IP SAN {ip} is not {node}'s InternalIP"
            if prefixes and not any(ipaddress.ip_address(ip) in p for p in prefixes):
                return f"IP SAN {ip} outside providerIpPrefixes"
        return None
    if signer == "kubernetes.io/kube-apiserver-client-kubelet":
        if user != cn and not user.startswith("system:bootstrap:"):
            return f"requester {user} is neither {cn} nor a bootstrap token"
        if not usages or not usages <= CLIENT:
            return f"usages {sorted(usages)} not within client-auth usages"
        if names:
            return "client request carries SANs"
        return None
    return f"signer {signer} is not a kubelet signer"

for csr in csrs["items"]:
    if (csr.get("status") or {}).get("conditions"):
        continue  # already Approved/Denied/Failed
    meta, spec = csr.get("metadata") or {}, csr.get("spec") or {}
    try:
        reason = check(csr)
    except Exception as e:  # a malformed object is skipped, never approved
        reason = f"malformed CSR object ({type(e).__name__})"
    fields = [meta.get("name", "?"), spec.get("signerName", "?"), spec.get("username", "?"), reason or ""]
    print("\x1f".join(str(f).replace("\x1f", " ").replace("\n", "\\n") for f in fields))
PY

# Captured first (not a process substitution) so a parser crash aborts the
# script instead of looking like an empty Pending list.
decisions=$(printf '%s' "$csrs" | python3 -I -c "$decide" "$regex" "$prefixes" "$nodes")

approved=0 skipped=0
while IFS=$'\x1f' read -r name signer user reason; do
    [ -n "$name" ] || continue
    if [ -z "$reason" ]; then
        echo "approve  $name  $signer  $user"
        $dry_run || kubectl certificate approve "$name" >/dev/null
        approved=$((approved + 1))
    else
        echo "SKIP     $name  $signer  $user: $reason"
        skipped=$((skipped + 1))
    fi
done <<<"$decisions"

echo "${approved} approved, ${skipped} left Pending$($dry_run && echo ' (dry run: nothing approved)')"
