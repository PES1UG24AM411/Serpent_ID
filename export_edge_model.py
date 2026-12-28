"""Optional ONNX export for the trained MobileNetV4 model.
Install ONNX dependencies first: pip install -r requirements-edge.txt
Run: python export_edge_model.py
"""
import json
from pathlib import Path
import torch
import timm

ROOT = Path(__file__).parent
MODEL_DIR = ROOT / "models"
LABELS_PATH = MODEL_DIR / "class_labels.json"
WEIGHTS_PATH = MODEL_DIR / "mobilenetv4_snake.pth"
CONFIG_PATH = MODEL_DIR / "model_config.json"

DEFAULT_ARCH = "mobilenetv4_conv_medium.e500_r256_in1k"
DEFAULT_IMAGE_SIZE = 256


def main():
    if not LABELS_PATH.is_file():
        raise SystemExit(f"Missing class labels file: {LABELS_PATH}")
    if not WEIGHTS_PATH.is_file():
        raise SystemExit(f"Missing trained model weights: {WEIGHTS_PATH}")

    labels = json.loads(LABELS_PATH.read_text(encoding="utf-8"))
    if not isinstance(labels, list) or not labels:
        raise SystemExit("class_labels.json must contain a non-empty list of labels.")

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.is_file() else {}
    if not isinstance(config, dict):
        config = {}

    model_name = config.get("architecture", DEFAULT_ARCH)
    image_size = int(config.get("image_size", DEFAULT_IMAGE_SIZE))

    model = timm.create_model(model_name, pretrained=False, num_classes=len(labels))
    state_dict = torch.load(WEIGHTS_PATH, map_location="cpu", weights_only=True)
    model.load_state_dict(state_dict)
    model.eval()

    example = torch.randn(1, 3, image_size, image_size)
    out = MODEL_DIR / "serpentid_mobilenetv4.onnx"
    torch.onnx.export(
        model,
        example,
        str(out),
        input_names=["image"],
        output_names=["logits"],
        dynamic_axes={"image": {0: "batch"}, "logits": {0: "batch"}},
        opset_version=17,
    )
    print(f"Exported {out}")


if __name__ == "__main__":
    main()
