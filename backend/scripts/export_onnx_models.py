"""Export YOLOv8 (best.pt, yolov8n.pt) and Stage-1 SigLIP vision encoder to CPU ONNX.

Generates self-contained ONNX artifacts in backend/models/:
- best.onnx          (SKU-110K shelf product detector)
- yolov8n.onnx       (COCO negative-object gatekeeper)
- siglip_vision.onnx (SigLIP image tower)
- siglip_prompts.npz (precomputed normalized prompt embeddings, logit_scale, logit_bias)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np

BACKEND_DIR = Path(__file__).resolve().parents[1]
MODELS_DIR = BACKEND_DIR / "models"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("YOLO_CONFIG_DIR", str(BACKEND_DIR / ".ultralytics_cache"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")


def export_yolo_to_onnx(pt_path: Path, onnx_path: Path) -> Path:
    from ultralytics import YOLO

    model = YOLO(str(pt_path))
    exported = Path(model.export(format="onnx", imgsz=640, dynamic=False, simplify=False))
    if exported.resolve() != onnx_path.resolve():
        if onnx_path.exists():
            onnx_path.unlink()
        exported.rename(onnx_path)
    print(f"Exported YOLO ONNX: {onnx_path} ({onnx_path.stat().st_size:,} bytes)")
    return onnx_path


def export_siglip_prompts(npz_path: Path):
    """Write the prompt embeddings. Needs only the text tower, so prompts can change without a new ONNX file."""
    import torch
    from transformers.models.siglip import SiglipModel, SiglipProcessor

    from gatekeeper import ARTIFICIAL_PROMPTS, NEGATIVE_PROMPTS, SIGLIP_MODEL_ID, STORE_PROMPTS, _extract_tensor

    processor = SiglipProcessor.from_pretrained(SIGLIP_MODEL_ID, local_files_only=True, use_fast=False)
    model = SiglipModel.from_pretrained(SIGLIP_MODEL_ID, local_files_only=True)
    model.eval()

    def embed(prompts):
        inputs = processor(text=prompts, padding="max_length", truncation=True, return_tensors="pt")
        out = _extract_tensor(model.get_text_features(**inputs))
        return (out / out.norm(p=2, dim=-1, keepdim=True)).cpu().numpy().astype(np.float32)

    with torch.no_grad():
        text_embeds = embed(STORE_PROMPTS + [p for p, _ in NEGATIVE_PROMPTS])
        artificial_embeds = embed([p for p, _ in ARTIFICIAL_PROMPTS])
        logit_scale = float(model.logit_scale.exp().item())
        logit_bias = float(model.logit_bias.item())

    np.savez(
        npz_path,
        text_embeds=text_embeds,
        n_store=np.array([len(STORE_PROMPTS)], dtype=np.int32),
        neg_codes=np.array([code for _, code in NEGATIVE_PROMPTS]),
        artificial_embeds=artificial_embeds,
        artificial_codes=np.array([code for _, code in ARTIFICIAL_PROMPTS]),
        logit_scale=np.array([logit_scale], dtype=np.float32),
        logit_bias=np.array([logit_bias], dtype=np.float32),
    )
    print(f"Saved SigLIP prompt bank: {npz_path} ({npz_path.stat().st_size:,} bytes)")
    return model


def export_siglip_vision_to_onnx(onnx_path: Path, npz_path: Path) -> None:
    import torch
    import torch.nn as nn
    from transformers.models.siglip import SiglipModel

    model = export_siglip_prompts(npz_path)

    class _SiglipImageTower(nn.Module):
        def __init__(self, siglip: SiglipModel):
            super().__init__()
            self.siglip = siglip

        def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
            out = self.siglip.get_image_features(pixel_values=pixel_values)
            if hasattr(out, "pooler_output") and out.pooler_output is not None:
                emb = out.pooler_output
            elif hasattr(out, "image_embeds"):
                emb = out.image_embeds
            else:
                emb = out
            return emb / emb.norm(p=2, dim=-1, keepdim=True)

    tower = _SiglipImageTower(model).eval()
    dummy = torch.zeros(1, 3, 224, 224, dtype=torch.float32)

    export_kwargs = dict(
        input_names=["pixel_values"],
        output_names=["image_embeds"],
        opset_version=17,
        do_constant_folding=True,
    )
    try:
        torch.onnx.export(tower, dummy, str(onnx_path), dynamo=False, **export_kwargs)
    except TypeError:
        torch.onnx.export(tower, dummy, str(onnx_path), **export_kwargs)

    print(f"Exported SigLIP ONNX: {onnx_path} ({onnx_path.stat().st_size:,} bytes)")


def main() -> None:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    export_yolo_to_onnx(MODELS_DIR / "best.pt", MODELS_DIR / "best.onnx")
    export_yolo_to_onnx(MODELS_DIR / "yolov8n.pt", MODELS_DIR / "yolov8n.onnx")
    export_siglip_vision_to_onnx(MODELS_DIR / "siglip_vision.onnx", MODELS_DIR / "siglip_prompts.npz")


if __name__ == "__main__":
    main()
