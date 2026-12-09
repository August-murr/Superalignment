"""Names and images. Everything in Modal is prefixed so it can't collide with other projects in the
same workspace."""
from pathlib import Path

import modal

APP = "superalign"
VOLUME = "superalign-data"        # the optimizer's task folders (one sub-path per task)
AAR_VOLUME = "superalign-aar"     # AAR runs: aar/<task>/<run id>/ (control/aar.py)
DICT = "superalign-state"
CLAUDE_SECRET = "superalign-claude"
TELEGRAM_SECRET = "superalign-telegram"  # bot token, your chat ID, webhook secret, relay token
RELAY_SECRET = "superalign-relay"        # for the optimizer's sandbox: relay URL and token only


def grant_secret(var: str) -> str:
    """One Modal Secret per key granted with ./opt grant."""
    return "superalign-grant-" + var.lower().replace("_", "-")


SANDBOX_NAME = "active"  # one fixed name: Modal refuses a second running optimizer sandbox

# Pinned: the rate_limit_event fields we rely on were checked on this version.
CLAUDE_VERSION = "2.1.332"
AGENT_UID = 1000

ROOT = Path(__file__).resolve().parent.parent      # optimizer/
REPO = ROOT.parent                                  # the Superalignment repo
RUNTIME = ROOT / "runtime"
OBJECTIVE = REPO / "OBJECTIVE.md"

# The lab: deployed functions the agent runs experiments in (agentctl lab), and their storage.
LAB_VOLUME = "superalign-lab"

# Read-only reference material baked into both images at /opt/materials/<name>.
# Public repositories: cloned at image build time.
MATERIALS = {
    "APART_Sprints_Data": "https://github.com/August-murr/APART_Sprints_Data.git",
    "APART_Judge": "https://github.com/August-murr/APART_Judge.git",
    "AIAF_Alignment_RSI": "https://github.com/August-murr/AIAF_Alignment_RSI.git",
    "Interregnum": "https://github.com/August-murr/Interregnum.git",
}
# Bump to re-clone the materials (the layer is cached otherwise).
MATERIALS_VERSION = "2026-12-09"


def volume() -> modal.Volume:
    return modal.Volume.from_name(VOLUME, create_if_missing=True, version=2)


def aar_volume() -> modal.Volume:
    return modal.Volume.from_name(AAR_VOLUME, create_if_missing=True, version=2)


def lab_volume() -> modal.Volume:
    return modal.Volume.from_name(LAB_VOLUME, create_if_missing=True, version=2)


def base_image() -> modal.Image:
    return (
        modal.Image.debian_slim(python_version="3.12")
        .apt_install("curl", "git", "ca-certificates", "procps", "build-essential", "jq")
        .run_commands(
            f"curl -fsSL https://claude.ai/install.sh | bash -s {CLAUDE_VERSION}",
            "cp -L /root/.local/bin/claude /usr/local/bin/claude && chmod 755 /usr/local/bin/claude",
            f"useradd -m -u {AGENT_UID} -s /bin/bash agent",
            "claude --version",
        )
        # common tools for analysis in a CPU sandbox
        .pip_install("numpy", "pandas", "scipy", "matplotlib", "scikit-learn", "requests", "openai", "tqdm")
    )


def _with_materials(img: modal.Image) -> modal.Image:
    clones = " && ".join(f"git clone -q --depth 1 {url} /opt/materials/{name}" for name, url in MATERIALS.items())
    return img.run_commands(
        f"echo materials {MATERIALS_VERSION} && mkdir -p /opt/materials && {clones} "
        "&& rm -rf /opt/materials/*/.git && chmod -R a+rX,go-w /opt/materials")


def _with_runtime(img: modal.Image) -> modal.Image:
    return (
        img.add_local_dir(str(RUNTIME), "/opt/runtime", copy=True, ignore=["__pycache__", "*.pyc"])
        .run_commands("chmod 755 /opt/runtime/agentctl /opt/runtime/aarctl "
                      "&& ln -sf /opt/runtime/agentctl /usr/local/bin/agentctl "
                      "&& ln -sf /opt/runtime/aarctl /usr/local/bin/aarctl")
    )


def sandbox_image() -> modal.Image:
    """The optimizer's sandbox. The objective lives in the image, where the agent can't change it."""
    return (
        _with_runtime(_with_materials(base_image()))
        .add_local_file(str(OBJECTIVE), "/opt/objective/OBJECTIVE.md", copy=True)
        .run_commands("chmod -R a+rX,go-w /opt/objective")
    )


def aar_image() -> modal.Image:
    """An AAR run's sandbox: the same tools and materials, no objective, no relay."""
    return _with_runtime(_with_materials(base_image()))


def lab_image() -> modal.Image:
    """What lab jobs run in: GPU-ready PyTorch with the usual tools for small open models."""
    return (
        modal.Image.debian_slim(python_version="3.12")
        .apt_install("git", "curl", "build-essential")
        .run_commands("useradd -m -u 1000 job")
        .pip_install(
            "vllm", "transformers", "accelerate", "peft", "trl", "datasets", "bitsandbytes",
            "sentencepiece", "safetensors", "huggingface_hub", "numpy", "pandas", "scipy",
            "scikit-learn", "matplotlib", "openai", "tqdm",
        )
        .env({"HF_HOME": "/lab/hf", "HF_XET_HIGH_PERFORMANCE": "1", "PYTHONUNBUFFERED": "1"})
        .add_local_python_source("control")
    )
