"""Build-time conversion of the ModelScope DAMO plate detector. The application only needs ONNX Runtime."""

import argparse
import importlib.util
from importlib.metadata import distribution
from pathlib import Path


def main():
    import torch
    import onnx

    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = distribution("modelscope").locate_file(
        "modelscope/pipelines/cv/ocr_utils/model_resnet18_half.py"
    )
    spec = importlib.util.spec_from_file_location("damo_plate_architecture", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    net = module.LicensePlateDet()
    checkpoint = torch.load(str(args.checkpoint), map_location="cpu", weights_only=True)
    net.load_state_dict(checkpoint.get("state_dict", checkpoint))

    class HeatmapAndCorners(torch.nn.Module):
        def __init__(self, network):
            super().__init__()
            self.network = network

        def forward(self, bgr):
            pred = self.network(bgr)[0]
            return pred["hm"].sigmoid(), pred["wh"], pred["reg"]

    torch.set_num_threads(3)
    model = HeatmapAndCorners(net).eval()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with torch.inference_mode():
        torch.onnx.export(
            model,
            torch.zeros(1, 3, 512, 512),
            str(args.output),
            input_names=["bgr"],
            output_names=["confidence", "corners", "offset"],
            opset_version=17,
            do_constant_folding=True,
        )
    onnx.checker.check_model(str(args.output))
    print("Validated", args.output, args.output.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
