"""Make an INT8 copy of the SigLIP image encoder and compare its scores with the original.

    python scripts/quantize_siglip.py [images_or_folders ...]

Ship the INT8 file only if every photo gets the same accept/reject verdict.
"""

from __future__ import annotations

import sys
from pathlib import Path

from onnxruntime.quantization import QuantType, quantize_dynamic

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from onnx_yolo import OnnxSiglipClassifier  # noqa: E402

MODELS = BACKEND_DIR / "models"


def vetoed(s: dict) -> bool:
    """Same rule as gatekeeper.evaluate_single_image."""
    s_sig, n_sig = s["store_score"], s["top_negative_score"]
    softmax_veto = s["negative_softmax"] >= 0.65 and s["store_softmax"] <= 0.35
    return softmax_veto or (n_sig > s_sig * 1.15 and n_sig >= 0.05) or (s_sig < 0.01 and n_sig > s_sig)


def main() -> None:
    source = MODELS / "siglip_vision.onnx"
    target = MODELS / "siglip_vision.int8.onnx"
    quantize_dynamic(source, target, weight_type=QuantType.QUInt8, op_types_to_quantize=["MatMul"])
    print(f"size: {source.stat().st_size / 1e6:.0f} MB -> {target.stat().st_size / 1e6:.0f} MB")

    images = []
    for arg in map(Path, sys.argv[1:]):
        images += sorted(arg.rglob("*.jp*g")) if arg.is_dir() else [arg]
    full = OnnxSiglipClassifier(source, MODELS / "siglip_prompts.npz")
    small = OnnxSiglipClassifier(target, MODELS / "siglip_prompts.npz")
    disagreements = 0
    for path in images:
        a, b = full.score_image(str(path)), small.score_image(str(path))
        disagreements += vetoed(a) != vetoed(b)
        print(
            f"{path.name:28s} store {a['store_softmax']:.3f}->{b['store_softmax']:.3f} "
            f"negative {a['negative_softmax']:.3f}->{b['negative_softmax']:.3f} veto {vetoed(a)}->{vetoed(b)}"
        )
    print(f"images={len(images)} verdict_disagreements={disagreements}")


if __name__ == "__main__":
    main()
