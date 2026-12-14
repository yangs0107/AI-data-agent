"""Build the local car-logo-only ONNX head from the pinned YOLO11l checkpoint."""

import argparse
import hashlib
import os
from pathlib import Path

EXPECTED = "b710d8af76023462833260f646b9b04f237f5bccc4e4017aaa443db93a08f658"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("backend/assets/car_logo/exp4.onnx"))
    args = parser.parse_args()
    with args.checkpoint.open("rb") as file:
        if hashlib.sha256(file.read()).hexdigest() != EXPECTED:
            raise ValueError("请选择指定的 car_logo_exp4/weights/best.pt")
    os.environ.update(YOLO_OFFLINE="true", YOLO_AUTOINSTALL="false")
    import torch
    import onnx
    import onnxruntime as ort
    import numpy as np
    from ultralytics import YOLO

    class LogoOnly(torch.nn.Module):
        def __init__(self, network):
            super().__init__()
            self.network = network

        def forward(self, image):
            predictions = self.network(image)
            # Keep decoded xywh and only the class-80 probability. No car or person boxes.
            return torch.cat((predictions[:, :4], predictions[:, 84:85]), dim=1)

    torch.set_num_threads(3)
    model = YOLO(str(args.checkpoint), task="detect", verbose=False)
    if len(model.names) != 81 or model.names.get(80) != "carlogo":
        raise ValueError("车标类别与指定权重不符")
    net = model.model.float().eval().fuse(verbose=False)
    head = net.model[-1]
    head.export, head.format, head.dynamic = True, "onnx", False
    wrapper = LogoOnly(net).eval()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with torch.inference_mode():
        x = torch.rand((1, 3, 640, 640), generator=torch.Generator().manual_seed(23))
        expected = wrapper(x).numpy()
        torch.onnx.export(
            wrapper,
            x,
            str(args.output),
            input_names=["rgb"],
            output_names=["logos"],
            opset_version=17,
            do_constant_folding=True,
        )
    onnx.checker.check_model(str(args.output))
    session = ort.InferenceSession(str(args.output), providers=["CPUExecutionProvider"])
    result = session.run(["logos"], {"rgb": x.numpy()})[0]
    assert result.shape == (1, 5, 8400)
    np.testing.assert_allclose(result[:, :4], expected[:, :4], atol=0.1, rtol=1e-3)
    np.testing.assert_allclose(result[:, 4], expected[:, 4], atol=2e-5, rtol=1e-3)
    print(
        "Validated",
        args.output,
        args.output.stat().st_size,
        hashlib.sha256(args.output.read_bytes()).hexdigest(),
    )


if __name__ == "__main__":
    main()
