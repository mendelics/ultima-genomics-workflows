#!/usr/bin/env python3
"""Convert Ultima's workflows from AWS HealthOmics to GCP (Cromwell + GCP Batch), in place.

Upstream (Ultimagen/healthomics-workflows) targets AWS HealthOmics; this fork runs on GCP only.
After merging an upstream release, run this script and commit the result. It is idempotent, and
`--check` exits 1 when something still needs converting, which the CI uses so a merge cannot
leave AWS settings behind.

Steps (all by default; pick some with --steps):

  references      s3:// paths become gs:// ones. Ultima's resource bucket maps to the
                  gs://ULTIMA_REFERENCES placeholder, which the build replaces with the GCS
                  mirror of that bucket (REFERENCES_PREFIX; filled by
                  copy_references_s3_to_gcs.py). Broad's references map to Broad's public GCS
                  bucket, which has the same layout, and anything else (examples, placeholders)
                  keeps its path under gs://.
  gpu-runtime     the HealthOmics-only runtime key `omicsResourceFallbackOrder` is replaced by
                  the cpu and memory it carries. In UGCallVariants it is the only place they are
                  declared: without them GCP Batch starts the T4 VM with 1 vCPU and 1 GB and
                  call_variants is OOM-killed.
  cloud-provider  input templates set cloud_provider_override to "gcp" instead of "aws".
  ssd-disks       tasks that copy a whole CRAM to their disk get an SSD disk instead of an HDD
                  one. HealthOmics ignores `disks`, so upstream never sized them for GCP, where
                  an HDD (pd-standard) disk writes at a speed proportional to its size: on disks
                  of 104 to 160 GB, copying a 98 GB CRAM took 2.8 to 5.6 h before the tool ran.
  l4-gpu          the EfficientDV GPU tasks run on an NVIDIA L4 (G2 machine, g2-standard-<cpu>)
                  instead of the T4 that upstream's `gpuType` names. HealthOmics ignores that
                  key and tries the L4 first; on GCP call_variants kept the T4 100% busy and ran
                  1.6x faster on an L4, which costs less per sample even at a higher hourly price.
                  They get one spot attempt before an on-demand one.
  spot-tasks      short CPU tasks whose runtime has no `preemptible` get two spot attempts
                  before an on-demand one. Without the key they always ran on-demand: in a
                  germline_pipeline run they were haplotype sampling, post-processing and QC,
                  each under 1.5 h.
  aws-only-files  AWS-only content is deleted: the HealthOmics terraform, the HealthOmics
                  scripts, the GitHub workflow that runs their validators and each workflow's
                  *_params_def.json (HealthOmics parameter template).

Text steps apply to .wdl, .json and .md files under workflows/ and tests/.

`noAddress` is left as upstream has it: most tasks run without an external IP. The Batch backend
must therefore give the task VMs a network and subnetwork with Private Google Access, and Cloud
NAT to pull images from Docker Hub.
"""

import argparse
import pathlib
import re
import shutil
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
TEXT_DIRS = ("workflows", "tests")
TEXT_SUFFIXES = {".wdl", ".json", ".md"}

# The repository is public and names no bucket of ours, so Ultima's resource bucket maps to a
# placeholder that the build replaces with REFERENCES_PREFIX (.circleci/release_lib.sh). Uppercase
# makes it an invalid bucket name: a WDL used without the build fails instead of reading from a
# bucket somebody else could create under that name.
REFERENCES_PLACEHOLDER = "gs://ULTIMA_REFERENCES"

# Longest prefix first: the catch-all must not shadow the specific buckets.
S3_TO_GCS = [
    ("s3://ultimagen-workflow-resources-us-east-1", REFERENCES_PLACEHOLDER),
    ("s3://broad-references", "gs://gcp-public-data--broad-references"),
    ("s3://", "gs://"),
]

AWS_ONLY_PATHS = [
    "terraform/healthomics-wdl-env",
    "scripts/healthomics_support",
    "scripts/healthomics_wf",
    ".github/workflows/workflows_validator.yml",
]
AWS_ONLY_GLOBS = ["workflows/*/*_params_def.json"]


def convert_references(path, text):
    for src, dst in S3_TO_GCS:
        text = text.replace(src, dst)
    return text


OMICS_BLOCK = re.compile(r"\n([ \t]*)omicsResourceFallbackOrder: \[[^\n]*(?P<body>.*?)\n[ \t]*\]", re.S)


def convert_gpu_runtime(path, text):
    if path.suffix != ".wdl":
        return text

    def replace(m):
        body = m.group("body")
        cpu = re.search(r'"cpu": ([^,}]+)', body)
        mem = re.search(r'"memory": ("[^"]+")', body)
        if not (cpu and mem):
            sys.exit(f"{path}: omicsResourceFallbackOrder without cpu and memory; convert it by hand")
        indent = m.group(1)
        return f"\n{indent}cpu: {cpu.group(1).strip()}\n{indent}memory: {mem.group(1)}"

    return OMICS_BLOCK.sub(replace, text)


def convert_cloud_provider(path, text):
    if path.suffix != ".json":
        return text
    return re.sub(r'("[\w.]*cloud_provider_override"[ \t]*:[ \t]*)"aws"', r'\1"gcp"', text)


# Tasks that localize the whole input CRAM, by task name, wherever a workflow folder has a copy.
# On a run of a 98 GB CRAM, the copy alone took 2.8 to 5.6 h on each of these tasks' HDD disks,
# while ConvertCramToFastq, whose disk upstream already makes SSD, copied it in 13 min.
SSD_TASKS = {
    "ExtractCoverageOverCramByLoci",  # CNV DepthTrack (and the cn.mops coverage)
    "SplitReadCnvCandidates",
    "PairCnvCandidates",
    "AnnotateWithSplitReadsInfo",  # CNV
    "RefineCNVBreakpoints",  # CNV
    "PoolReads",  # SegDup
    "CallCNV",  # SegDup
    "ParascopyCall",  # SegDup
    "LpaCaller",  # SegDup
    "GenotypeSTR",
    "T1KHLAGenotyping",
    "T1KKIRGenotyping",
    "DepthOfCoverage",  # PGx
}

# A task runs from its `task` line to the next top-level definition: a command block may have a
# `}` in column 0, so the closing brace does not mark its end.
TOP_LEVEL = re.compile(r"^(?:task|workflow|struct)\b", re.M)
TASK_NAME = re.compile(r"^task[ \t]+(\w+)")
HDD_DISKS = re.compile(r'^([ \t]*disks:[^\n]*?)\bHDD\b', re.M)
SSD_DISKS = re.compile(r'^[ \t]*disks:[^\n]*\bSSD\b', re.M)


def convert_ssd_disks(path, text):
    if path.suffix != ".wdl":
        return text
    starts = [m.start() for m in TOP_LEVEL.finditer(text)] + [len(text)]
    out = [text[: starts[0]]]
    for begin, end in zip(starts, starts[1:]):
        block = text[begin:end]
        name = TASK_NAME.match(block)
        if name and name.group(1) in SSD_TASKS:
            block, n = HDD_DISKS.subn(r"\1SSD", block)
            if n == 0 and not SSD_DISKS.search(block):
                sys.exit(f"{path}: task {name.group(1)} has no HDD or SSD `disks`; convert it by hand")
        out.append(block)
    return "".join(out)


# CPU tasks that upstream leaves without `preemptible`, so GCP Batch always ran them on-demand.
# All are short (under 1.5 h each in a germline_pipeline run), so a preemption costs little. The
# GPU tasks get their spot attempt from the l4-gpu step, with a single try: they run for an hour or
# more and a preemption loses all they did.
SPOT_TASKS = {
    # haplotype sampling, before make_examples
    "ConvertCramToFastq",
    "KmerCountingKMC",
    "SampleHaplotypes",
    "ExtractPathsFasta",
    "SlidingWindows",
    "Minimap2Align",
    # EfficientDV helpers, post-processing and QC
    "ScatterIntervalList",
    "IntervalListTotalLength",
    "FastaLengthFromIndex",
    "UGPostProcessing",
    "QCReport",
    "RemoveRefCalls",
    "CallROH",
}
SPOT_TRIES = 2

RUNTIME_BLOCK = re.compile(r"^[ \t]*runtime[ \t]*\{[ \t]*\n(?P<body>.*?)(?=^[ \t]*\}[ \t]*$)", re.M | re.S)


def convert_spot_tasks(path, text):
    if path.suffix != ".wdl":
        return text
    starts = [m.start() for m in TOP_LEVEL.finditer(text)] + [len(text)]
    out = [text[: starts[0]]]
    for begin, end in zip(starts, starts[1:]):
        block = text[begin:end]
        name = TASK_NAME.match(block)
        if name and name.group(1) in SPOT_TASKS:
            runtime = RUNTIME_BLOCK.search(block)
            if not runtime or re.search(r"^[ \t]*gpu", runtime.group("body"), re.M):
                sys.exit(f"{path}: task {name.group(1)} has no CPU-only runtime block; convert it by hand")
            body = runtime.group("body")
            if not re.search(r"^[ \t]*preemptible[ \t]*:", body, re.M):
                indent = re.match(r"[ \t]*", next(l for l in body.splitlines() if l.strip())).group(0)
                at = runtime.end("body")
                block = f"{block[:at]}{indent}preemptible: {SPOT_TRIES}\n{block[at:]}"
        out.append(block)
    return "".join(out)


# EfficientDV GPU tasks. Upstream's `gpuType` names a T4, but HealthOmics ignores it and tries an L4
# first (gpu_tier_order). On GCP an L4 needs a G2 machine, which has 4 GB per vCPU, so `cpu` must be a
# G2 size (4, 8, 12, 16, 24, 32, 48 or 96) and `memory` at most 4 GB per vCPU; the defaults (8 vCPU,
# 24 GB) fit g2-standard-8. UGSerializeONNX goes with UGCallVariants because a TensorRT engine
# serialized on one GPU architecture does not load on another.
L4_TASKS = {"UGCallVariants", "UGSerializeONNX"}
# On an L4, call_variants took 1.2 h on a 43x sample. One spot attempt costs about 40% of the
# on-demand price; if it is preempted, Cromwell retries the task on-demand.
GPU_SPOT_TRIES = 1
T4_GPU = re.compile(r'^([ \t]*)gpuType:[ \t]*"nvidia-tesla-t4"[ \t]*\n', re.M)
L4_GPU = re.compile(r'^[ \t]*gpuType:[ \t]*"nvidia-l4"', re.M)


def convert_l4_gpu(path, text):
    if path.suffix != ".wdl":
        return text
    starts = [m.start() for m in TOP_LEVEL.finditer(text)] + [len(text)]
    out = [text[: starts[0]]]
    for begin, end in zip(starts, starts[1:]):
        block = text[begin:end]
        name = TASK_NAME.match(block)
        if name and name.group(1) in L4_TASKS:
            if T4_GPU.search(block):
                block = T4_GPU.sub(
                    lambda m: f'{m.group(1)}gpuType: "nvidia-l4"\n'
                    f'{m.group(1)}predefinedMachineType: "g2-standard-" + num_cpus\n',
                    block,
                    count=1,
                )
            elif not L4_GPU.search(block):
                sys.exit(f"{path}: task {name.group(1)} has no T4 or L4 gpuType; convert it by hand")
            runtime = RUNTIME_BLOCK.search(block)
            if not re.search(r"^[ \t]*preemptible[ \t]*:", runtime.group("body"), re.M):
                block = re.sub(
                    r"^([ \t]*)(predefinedMachineType:[^\n]*\n)",
                    lambda m: f"{m.group(1)}{m.group(2)}{m.group(1)}preemptible: {GPU_SPOT_TRIES}\n",
                    block,
                    count=1,
                    flags=re.M,
                )
        out.append(block)
    return "".join(out)


TEXT_STEPS = {
    "references": convert_references,
    "gpu-runtime": convert_gpu_runtime,
    "l4-gpu": convert_l4_gpu,
    "cloud-provider": convert_cloud_provider,
    "ssd-disks": convert_ssd_disks,
    "spot-tasks": convert_spot_tasks,
}
STEPS = [*TEXT_STEPS, "aws-only-files"]


def text_files():
    for d in TEXT_DIRS:
        for p in sorted((REPO / d).rglob("*")):
            if p.is_file() and p.suffix in TEXT_SUFFIXES:
                yield p


def aws_only_files():
    found = [REPO / p for p in AWS_ONLY_PATHS if (REPO / p).exists()]
    for pattern in AWS_ONLY_GLOBS:
        found += sorted(REPO.glob(pattern))
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--steps", default=",".join(STEPS), help=f"comma-separated subset of: {', '.join(STEPS)}")
    ap.add_argument("--check", action="store_true", help="change nothing; exit 1 if anything would change")
    args = ap.parse_args()

    steps = [s.strip() for s in args.steps.split(",") if s.strip()]
    unknown = [s for s in steps if s not in STEPS]
    if unknown:
        ap.error(f"unknown step(s): {', '.join(unknown)}")

    pending = []
    for path in text_files():
        original = path.read_text()
        text = original
        for step in steps:
            if step in TEXT_STEPS:
                text = TEXT_STEPS[step](path, text)
        if text != original:
            pending.append(path)
            if not args.check:
                path.write_text(text)

    removed = aws_only_files() if "aws-only-files" in steps else []
    for path in removed:
        if not args.check:
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    for path in pending:
        print(f"{'needs conversion' if args.check else 'converted'}: {path.relative_to(REPO)}")
    for path in removed:
        print(f"{'AWS-only, remove' if args.check else 'removed'}: {path.relative_to(REPO)}")
    if args.check and (pending or removed):
        print("run scripts/convert_to_gcp.py and commit the result", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
