#!/bin/bash
set -euo pipefail

# Default to dry-run for safety unless DRY_RUN=false is explicitly passed.
DRY_RUN="${DRY_RUN:-true}"
if [[ "${DRY_RUN}" != "true" && "${DRY_RUN}" != "false" ]]; then
  echo "ERROR: DRY_RUN must be 'true' or 'false' (got '${DRY_RUN}')." >&2
  exit 1
fi

# -----------------------------------------------------------------------------
# 1. Workspace & Directory Resolution
# -----------------------------------------------------------------------------
# Navigate to the root of the repository
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

echo "=== Building and Releasing from: ${REPO_DIR} (DRY_RUN=${DRY_RUN}) ==="

# -----------------------------------------------------------------------------
# 2. Environment & Tooling Setup
# -----------------------------------------------------------------------------
PYENV_VER="3.12"

echo "=== Installing pyenv Python version (if needed): ${PYENV_VER} ==="
pyenv install -s "${PYENV_VER}"

echo "=== Activating pyenv Python version: ${PYENV_VER} ==="
pyenv global "${PYENV_VER}"

# Setup virtual environment for releasing
python3 -m venv .venv
source ./.venv/bin/activate

# Install standard Python build and packaging tools
python3 -m pip install --require-hashes -r .kokoro/requirements.txt

# -----------------------------------------------------------------------------
# 3. Clean and Build Distribution Packages
# -----------------------------------------------------------------------------
echo "=== Cleaning previous build artifacts ==="
rm -rf dist/ build/ *.egg-info

echo "=== Building sdist and wheel ==="
python3 -m build

echo "=== Validating built packages with twine ==="
twine --version
twine check dist/*

echo "=== Verifying wheel and sdist contents ==="
python3 - <<'PY'
import email, pathlib, re, tarfile, tomllib, zipfile

project = tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
version = project["version"]
if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
  raise SystemExit(f"project.version must match X.Y.Z (got {version!r})")

dist = pathlib.Path("dist")
wheels = list(dist.glob("*.whl"))
sdists = list(dist.glob("*.tar.gz"))
if len(wheels) != 1 or len(sdists) != 1:
  raise SystemExit(f"Expected 1 wheel and 1 sdist, got {len(wheels)} and {len(sdists)}")

required_data = {"ads_mcp/gaql_resources.txt", "ads_mcp/tools_config.yaml"}

with zipfile.ZipFile(wheels[0]) as zf:
  names = set(zf.namelist())
  missing = required_data - names
  if missing:
    raise SystemExit(f"Wheel is missing package data: {sorted(missing)}")
  metadata_names = [n for n in names if n.endswith(".dist-info/METADATA")]
  license_names = [n for n in names if ".dist-info/" in n and n.endswith("/LICENSE")]
  if len(metadata_names) != 1 or not license_names:
    raise SystemExit("Wheel is missing METADATA or LICENSE")
  metadata = email.message_from_bytes(zf.read(metadata_names[0]))
  if metadata["Version"] != version:
    raise SystemExit(f"Wheel version {metadata['Version']!r} != {version!r}")
  if not metadata.get_payload().strip():
    raise SystemExit("Wheel metadata is missing README content")

with tarfile.open(sdists[0], "r:gz") as tf:
  sdist_files = {n.partition("/")[2] for n in tf.getnames()}
missing_sdist = ({"LICENSE", "README.md"} | required_data) - sdist_files
if missing_sdist:
  raise SystemExit(f"Sdist is missing files: {sorted(missing_sdist)}")
PY

# -----------------------------------------------------------------------------
# 4. Upload to Internal Exit Gate Artifact Registry
# -----------------------------------------------------------------------------
EXIT_GATE_PROJECT="oss-exit-gate-prod"
EXIT_GATE_LOCATION="us"
EXIT_GATE_REPOSITORY="buyside-devrel--pypi"
PACKAGE_NAME="google-ads-mcp"

# Delete existing package from the Exit Gate staging repository if present.
# This prevents twine upload failures on retries or re-releases of the same version.
if gcloud artifacts packages describe "${PACKAGE_NAME}" \
    --project="${EXIT_GATE_PROJECT}" \
    --location="${EXIT_GATE_LOCATION}" \
    --repository="${EXIT_GATE_REPOSITORY}" &>/dev/null; then
  echo "=== Deleting existing package '${PACKAGE_NAME}' from Exit Gate staging repository ==="
  gcloud artifacts packages delete "${PACKAGE_NAME}" \
    --project="${EXIT_GATE_PROJECT}" \
    --location="${EXIT_GATE_LOCATION}" \
    --repository="${EXIT_GATE_REPOSITORY}" \
    --quiet
else
  echo "=== Skipping deletion. Package '${PACKAGE_NAME}' not found in staging repository. This is normal. 🙂 ==="
fi

# keyrings.google-artifactregistry-auth automatically handles authentication
# using the ambient Kokoro BYOSA Service Account.
EXIT_GATE_REPO="https://us-python.pkg.dev/oss-exit-gate-prod/buyside-devrel--pypi"

echo "=== Uploading packages to Exit Gate staging repository: ${EXIT_GATE_REPO} ==="
twine upload --repository-url "${EXIT_GATE_REPO}" dist/*

# -----------------------------------------------------------------------------
# 5. Trigger Exit Gate Release via GCS Manifest
# -----------------------------------------------------------------------------
# If DRY_RUN is set to "true", stop here so you can verify the AR staging
# without publishing to public PyPI.
if [[ "${DRY_RUN}" == "true" ]]; then
  echo "=== DRY_RUN is enabled. Skipping manifest upload to Exit Gate. ==="
  echo "Artifacts are staged in Artifact Registry."
  exit 0
fi

echo "=== Creating targeted release manifest for google-ads-mcp ==="
cat <<EOF > manifest.json
{
  "publish_all": false,
  "publishing_groups": [
    {
      "packages": [
        {
          "name": "google-ads-mcp"
        }
      ]
    }
  ]
}
EOF

EXIT_GATE_BUCKET="gs://oss-exit-gate-prod-projects-bucket/buyside-devrel/pypi/manifests"
MANIFEST_NAME="manifest-$(date +%Y%m%d%H%M%S).json"

echo "=== Uploading manifest to ${EXIT_GATE_BUCKET}/${MANIFEST_NAME} ==="
gcloud storage cp manifest.json "${EXIT_GATE_BUCKET}/${MANIFEST_NAME}"

echo "========================================================================="
echo "Release successfully triggered! Exit Gate will now verify BCID and publish to PyPI."
echo "========================================================================="
