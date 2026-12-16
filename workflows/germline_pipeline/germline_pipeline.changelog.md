# 1.38.1-mendelics.2

2026-12-15 (Date of Last Commit)

Tasks that copy the whole CRAM to their disk now get an SSD disk instead of an HDD one: in CNV, the depth track (`ExtractCoverageOverCramByLoci`), `SplitReadCnvCandidates`, `PairCnvCandidates`, `AnnotateWithSplitReadsInfo` and `RefineCNVBreakpoints`; SegDup's `PoolReads`, `CallCNV`, `ParascopyCall` and `LpaCaller`; `GenotypeSTR`; HLA's `T1KHLAGenotyping` and `T1KKIRGenotyping`; and PGx's `DepthOfCoverage`. A new step of `scripts/convert_to_gcp.py`, `ssd-disks`, makes the change, so it reaches every workflow folder with a copy of these tasks and survives upstream merges. Disk sizes do not change.

HealthOmics ignores `disks`, so upstream never sized them for GCP, where an HDD (pd-standard) disk writes at a speed proportional to its size. In a run of 1.38.1-mendelics.1 on a 43x paired-end WGS sample (98 GB CRAM):

* each of these tasks spent 2.8 to 5.6 h copying the CRAM (5 to 10 MB/s) on disks of 104 to 160 GB. `ConvertCramToFastq`, whose 293 GB disk upstream already makes SSD, copied the same CRAM in 13 min (126 MB/s);
* after the copy, `GenotypeSTR`, `LpaCaller` and `DepthOfCoverage` worked for 1 to 5 min;
* the five CNV tasks run one after another, each copying the CRAM again: 4.4 h in the depth track, then 5.3 h in `SplitReadCnvCandidates`, and so on. On a 15x sample (47 GB CRAM) the five took 18 of the run's 18.7 h;
* the copies, and the attempts preempted while copying, took 317 of the run's 864 vCPU-hours. SegDup's two 20-vCPU tasks sat idle for about 4 h each.

On SSD, in a rerun of the 43x sample, `DepthOfCoverage` and `PairCnvCandidates` copied the CRAM in 13 and 11 min (126 and 154 MB/s), and `PairCnvCandidates` finished in 28 min. An SSD disk costs about four times as much per GB-hour as an HDD one, which at these sizes and durations is cents per run.

Thirteen short CPU tasks had no `preemptible` in their runtime, so GCP Batch always ran them on-demand: haplotype sampling (`ConvertCramToFastq`, `KmerCountingKMC`, `SampleHaplotypes`, `ExtractPathsFasta`, `SlidingWindows`, `Minimap2Align`) and EfficientDV's `ScatterIntervalList`, `IntervalListTotalLength`, `FastaLengthFromIndex`, `UGPostProcessing`, `QCReport`, `RemoveRefCalls` and `CallROH`. A new step of `scripts/convert_to_gcp.py`, `spot-tasks`, gives them two spot attempts before an on-demand one. Each ran for under 1.5 h, and on spot they cost about a fifth as much. The GPU tasks get a single spot attempt instead, from the `l4-gpu` step (below).

The paired-end template now gives SV, HLA, CNV, PGx and STR two spot attempts (`sv_`, `hla_` and `cnv_preemptible_tries_override`, `pgx_` and `str_preemptible_tries`). They defaulted to one, so a single preemption sent the retry to on-demand; in the 43x run those retries took 18.4 VM-hours. VariantCalling and SegDup keep 2 and 3.

`call_variants` (and `UGSerializeONNX`, so that a serialized TensorRT engine matches the GPU that loads it) runs on an NVIDIA L4 in a `g2-standard-8` instead of a T4, through a new `l4-gpu` step of `scripts/convert_to_gcp.py`. Upstream's `gpuType` names a T4, but HealthOmics ignores it and tries the L4 first. In the 15x run, `call_variants` kept the T4 100% busy for 9.2 h while using 40% of its 8 vCPU, so the GPU sets the pace. An earlier GCP run on an L4 did 2,851 inferences/s against 1,744 on the T4. At list prices the L4 machine costs about 1.2 times as much per hour, so `call_variants` should take about 40% less time and cost about a quarter less per sample. Both tasks now get one spot attempt (`preemptible: 1`) before an on-demand one. They used to run only on-demand; a preemption loses the attempt, but on an L4 `call_variants` takes about an hour on a 43x sample, and the spot price is about 40% of the on-demand one.

This release has not completed a run on GCP yet.

# 1.38.1-mendelics.1

2026-12-10 (Date of Last Commit)

Updates the fork to release 1.38.1 of [`Ultimagen/healthomics-workflows`](https://github.com/Ultimagen/healthomics-workflows) (from 1.37.3), converted by `scripts/convert_to_gcp.py`. Nothing changes in the fork's own infrastructure changes.

What 1.38.0 and 1.38.1 bring to this pipeline:

* **Inputs renamed.** Inputs shared by VariantCalling and PGx are now set per stage: `keep_duplicates`, `add_ins_size_channel`, `optimal_coverages` and `min_variant_quality_*` became `dv_*` and `pgx_*`. The haplotype sampling inputs lost their prefix (`run_haplotype_sampling`, `ref_hapl`, `ref_gbz_for_haplotypes`, `num_haplotypes`, `include_reference_in_haplotypes`, `diploid_sampling_in_haplotypes`). `bed_graph`, `ref_files_for_tarball` and the `pgx_*` haplotype sampling inputs no longer exist. Input files written for 1.37.3 are rejected by Cromwell;
* **PGx** no longer runs haplotype sampling, which used to run a second time only for it;
* **CNV** computes its coverage from the CRAM and only with cn.mops, which the templates turn off (`run_cnmops = false`), and uses the filtering model v2.0.0 with decision threshold 28;
* **Images:** `make_examples` 3.6.2, `alignment` 4.1.8, `gridss` 1.1.2, `gripss` 2.4.2, `rematcher` 1.2.1, `ugbio_*` 1.36, `str_genotyper` 1.2.1. `call_variants` stays on `ultimagenomics/ncv:5.0.0` and gains `--karyotype`.

The paired-end template, `input_templates/germline_pipeline_template-PE.json`, now follows Ultima's paired-end template of each module at 1.38.1:

* VariantCalling uses the `pe/v1.3` GPU-ensemble model with `model_is_gpu_ensemble = true`, so the second pass runs as one in-GPU ensemble instead of five passes of the plain model, and the new `make_examples` arguments `--haps-candidate-min-haps 1 --haps-sw-params 10,-128,-30,-30,-5`. The 1.37.3 template kept the plain `pe/v1.2` model;
* PGx uses the `pe/v1.2.1` model trained without haplotypes;
* `dv_single_strand_filter` stays `false`, as in Ultima's paired-end template. Ultima suggested turning it on to cut the number of candidates; that is being tested as a per-run override and is not a default yet.

New references to mirror (`scripts/copy_references_s3_to_gcs.py` has them): both models above, `filtering_models/cnv_filtering_model_v2.0.0.pkl`, the two GIAB stratification BEDs the CNV stage reads and `monitor_1.2.sh`.

Validation: `womtool validate` on every entry point and template, and a complete run on GCP, without external IPs, of a 15x paired-end WGS sample with the paired-end template and `dv_single_strand_filter` overridden to `true`.

# 1.37.3-mendelics.1

2026-12-02 (Date of Last Commit)

First versioned release in this fork. It is the `germline_pipeline` of release 1.37.3 of [`Ultimagen/healthomics-workflows`](https://github.com/Ultimagen/healthomics-workflows), converted by `scripts/convert_to_gcp.py` to run on GCP only (Cromwell with GCP Batch). The science, the Docker images and the models are Ultima's; what changes is the infrastructure:

* references are read from a GCS mirror of Ultima's resource bucket, with the same keys. The mirror path is applied at build time (`REFERENCES_PREFIX`);
* the GPU `call_variants` task declares CPU and memory outside the HealthOmics-only block: 8 vCPU and 24 GB by default, next to 1 T4. Without them the VM came up with 1 vCPU and 1 GB and the task was killed for lack of memory;
* the input templates set `cloud_provider_override = "gcp"`.

A new paired-end template, `input_templates/germline_pipeline_template-PE.json`, is built from Ultima's paired-end template of each module, on the GRCh38_GIABv3_hs38d1 reference (`hg38_nist_v3_with_decoy`). It keeps the ordinary `pe/v1.2` model: the GPU-ensemble variant adopted by the 1.37.3 EfficientDV template is not validated yet.

Validation:

* with the same inputs, release 1.37.1 ran end to end on GCP on a paired-end WGS sample from Ultima's test run. That run gave every VM an external IP;
* the SNV and indel calls agreed with the VCF Ultima produced for the same sample;
* 1.37.3 has not run on GCP yet. It replaced `call_variants` with the `ultimagenomics/ncv:5.0.0` image, which has a different command line, and its compatibility with the T4 driver on GCP Batch is not confirmed.

`noAddress` is kept as in upstream, so most tasks run on VMs without an external IP. The Cromwell backend must provide a network and subnetwork with Private Google Access, and Cloud NAT. This release has not run on GCP without external IPs yet.

Details of each step, inputs and outputs: [germline_pipeline.md](germline_pipeline.md).
