import glob
import os
import re
import shutil

from grpc_tools import protoc

# Regenerates the gRPC stubs in v1/ from the vendored proto/ tree. Dev-time only
# (needs the grpcio-tools dev dependency); the generated v1/ is committed so
# runtime needs only grpcio. Run: uv run python -m kiri.transports.photon.generate
#
# proto/ is vendored (MIT) from the npm package @photon-ai/advanced-imessage,
# under package/proto/ -- the only place Photon publishes the wire contract. To
# pull a newer API: npm pack that package, replace proto/, and rerun this.
HERE = os.path.dirname(os.path.abspath(__file__))
PROTO = os.path.join(HERE, "proto")
OUT = os.path.join(HERE, "v1")
PKG = "kiri.transports.photon.v1"

# protoc emits nested imports (from photon.imessage.v1 import x_pb2); flatten the
# tree into one package and repoint those at the committed location. Leave
# google.protobuf alone -- it ships with the protobuf runtime.
_rewrites = [
    (re.compile(r"^from photon\.imessage\.v1 import "), f"from {PKG} import "),
    (re.compile(r"^from google\.api import "), f"from {PKG} import "),
]

raw = os.path.join(HERE, "_raw")
shutil.rmtree(raw, ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(raw)
os.makedirs(OUT)

protos = sorted(glob.glob(f"{PROTO}/photon/imessage/v1/*.proto")) + sorted(
    glob.glob(f"{PROTO}/google/api/*.proto")
)
well_known = os.path.join(os.path.dirname(protoc.__file__), "_proto")
rc = protoc.main(
    ["protoc", f"-I{PROTO}", f"-I{well_known}", f"--python_out={raw}", f"--grpc_python_out={raw}", *protos]
)
if rc != 0:
    raise SystemExit(f"protoc failed: {rc}")

for src in glob.glob(f"{raw}/**/*_pb2.py", recursive=True) + glob.glob(
    f"{raw}/**/*_pb2_grpc.py", recursive=True
):
    lines = []
    for line in open(src):
        for pattern, replacement in _rewrites:
            line = pattern.sub(replacement, line)
        lines.append(line)
    with open(os.path.join(OUT, os.path.basename(src)), "w") as f:
        f.writelines(lines)

shutil.rmtree(raw)
print(f"generated {len(os.listdir(OUT))} modules in {OUT}")
