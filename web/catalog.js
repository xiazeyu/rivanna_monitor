/**
 * GPU catalog: hardware facts + published SU billing rates, keyed by the Slurm
 * gres type name (`--gres=gpu:<key>:N`).
 *
 * tflops = **dense** BF16/FP16 tensor throughput, no sparsity. Vendor sheets
 * love to quote the 2:4-sparse number because it is twice as large, so every
 * entry here has to be checked against the dense column: mixing the two makes
 * one card look twice the size it is.
 *
 * perf = a deliberately rough composite index, **V100 = 100**. It is the
 * geometric mean of dense BF16 tensor, FP32, and memory bandwidth relative to
 * a V100, then rounded to the nearest 5: a single "how fast does this feel"
 * number rather than a spec. One peak figure alone misleads in both
 * directions: BF16 peaks flatter big tensor-core chips (a B200 reads as 18×
 * a V100, nobody experiences that), FP32 flatters workstation cards, and
 * bandwidth is what actually bounds half of real workloads. Memory *size* is
 * deliberately not in the blend: people pick a card for its VRAM themselves.
 * MIG slices carry the parent's index scaled by the slice fraction.
 *
 * su = SU charged per GPU-hour, from the published rate card at
 * rc.virginia.edu/services/compute-and-storage. It is only a fallback: the
 * collector reads live rates from each partition's TRESBillingWeights and those
 * win when present.
 */

export const GPU_CATALOG = {
  b200: {
    label: 'B200', arch: 'Blackwell', sm: 'sm_100', gen: 5,
    mem_gb: 180, bw: 8000, tflops: 2250, perf: 935, su: 76.17,
  },
  rtx_pro_6000: {
    // 251.9 dense, NOT the 503.8 NVIDIA headlines: that figure is 2:4 sparse.
    label: 'RTX PRO 6000', arch: 'Blackwell', sm: 'sm_120', gen: 5,
    mem_gb: 96, bw: 1792, tflops: 251.9, perf: 320, su: 33.43,
    note: 'Blackwell needs a PyTorch wheel built on CUDA 12.8+.',
  },
  h200: {
    label: 'H200', arch: 'Hopper', sm: 'sm_90', gen: 4,
    mem_gb: 141, bw: 4800, tflops: 989, perf: 565, su: 0,
  },
  a100_80gb: {
    label: 'A100 80GB', arch: 'Ampere', sm: 'sm_80', gen: 3,
    mem_gb: 80, bw: 2039, tflops: 312, perf: 190, su: 50.89,
  },
  a100: {
    label: 'A100 40GB', arch: 'Ampere', sm: 'sm_80', gen: 3,
    mem_gb: 40, bw: 1555, tflops: 312, perf: 175, su: 46.381,
  },
  a6000: {
    label: 'RTX A6000', arch: 'Ampere', sm: 'sm_86', gen: 3,
    mem_gb: 48, bw: 768, tflops: 154.8, perf: 140, su: 14.273,
  },
  a40: {
    label: 'A40', arch: 'Ampere', sm: 'sm_86', gen: 3,
    mem_gb: 48, bw: 696, tflops: 149.7, perf: 130, su: 18.669,
  },
  rtx3090: {
    label: 'RTX 3090', arch: 'Ampere', sm: 'sm_86', gen: 3,
    mem_gb: 24, bw: 936, tflops: 71, perf: 110, su: 11.323,
  },
  rtx2080: {
    label: 'RTX 2080 Ti', arch: 'Turing', sm: 'sm_75', gen: 2,
    mem_gb: 11, bw: 616, tflops: 53.8, perf: 65, su: 7.757,
  },
  v100: {
    label: 'V100', arch: 'Volta', sm: 'sm_70', gen: 1,
    mem_gb: 32, bw: 900, tflops: 125, perf: 100, su: 2.096,
    note: 'PyTorch 2.11+ dropped Volta from cu12.8/12.9 wheels, use a cu12.6 build.',
  },

  // --- MIG slices: real GPUs cut into fixed fractions. Compute/bandwidth are
  // the parent card scaled by the slice fraction; they cannot be merged, so a
  // slice is never a substitute for a whole card.
  '1g.10gb': {
    label: 'A100 MIG 1g.10gb', arch: 'Ampere', sm: 'sm_80', gen: 3,
    mem_gb: 10, bw: 222, tflops: 44.6, perf: 25, su: 0,
    mig: true, parent: 'a100', fraction: '1/7',
  },
  '1g.24gb': {
    label: 'RTX PRO 6000 MIG 1g.24gb', arch: 'Blackwell', sm: 'sm_120', gen: 5,
    mem_gb: 24, bw: 448, tflops: 63, perf: 80, su: 0,
    mig: true, parent: 'rtx_pro_6000', fraction: '1/4',
  },
  '2g.20gb': {
    label: 'A100 MIG 2g.20gb', arch: 'Ampere', sm: 'sm_80', gen: 3,
    mem_gb: 20, bw: 444, tflops: 89.1, perf: 50, su: 0,
    mig: true, parent: 'a100', fraction: '2/7',
  },
  '3g.40gb': {
    label: 'A100 MIG 3g.40gb', arch: 'Ampere', sm: 'sm_80', gen: 3,
    mem_gb: 40, bw: 666, tflops: 133.7, perf: 75, su: 0,
    mig: true, parent: 'a100', fraction: '3/7',
  },
};

// Slurm gres names are rarely consistent across a fleet: `rtx3090` and
// `rtx_3090` can both be in use at once, and A100 nodes often reveal 40 vs
// 80 GB only through ActiveFeatures (which the collector ships as `variant`).
const ALIASES = {
  a100_40gb: 'a100',
  'a100-sxm4-40gb': 'a100',
  'a100-sxm4-80gb': 'a100_80gb',
  a100x: 'a100',
  rtx2080ti: 'rtx2080',
  rtx_2080: 'rtx2080',
  rtx_2080_ti: 'rtx2080',
  rtx_3090: 'rtx3090',
  rtxpro6000: 'rtx_pro_6000',
  rtx6000: 'rtx_pro_6000',
  a6000ada: 'a6000',
  v100_32gb: 'v100',
  v100_16gb: 'v100',
};

const MIG_RE = /^(\d+)g\.(\d+)gb$/;

/** Slurm gres type (or its ActiveFeatures variant) -> catalog entry.
 *  Synthesises a plausible entry rather than failing on unknown hardware. */
export function gpuInfo(type) {
  const key = String(type || '').toLowerCase();
  const direct = GPU_CATALOG[key] || GPU_CATALOG[ALIASES[key]];
  if (direct) return { key, ...direct };

  const mig = key.match(MIG_RE);
  if (mig) {
    return {
      key, label: `MIG ${key}`, arch: 'unknown', gen: 3, mig: true,
      mem_gb: Number(mig[2]), bw: null, tflops: null, su: 0,
      fraction: `${mig[1]}g`, unknown: true,
    };
  }
  return {
    key, label: key === 'gpu' ? 'GPU (untyped)' : key.toUpperCase(),
    arch: 'unknown', gen: 3, mem_gb: null, bw: null, tflops: null, su: null,
    unknown: true,
  };
}

/** The composite perf index (V100 = 100). null when the card is unknown. */
export function perfScore(info) {
  return (info && info.perf) || null;
}
