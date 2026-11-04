"""Check actual Torch and Paddle CUDA operations inside the deployment image."""

import paddle
import torch


def main():
    if not torch.cuda.is_available():
        raise RuntimeError("PyTorch CUDA is unavailable; check image and GPU access")
    tensor = torch.ones(2, device="cuda:0")
    assert tensor.sum().item() == 2
    print("PyTorch GPU:", torch.cuda.get_device_name(0), "CUDA:", torch.version.cuda)
    del tensor
    torch.cuda.empty_cache()

    if not paddle.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
        raise RuntimeError("Paddle CUDA is unavailable; check GPU wheel and libraries")
    paddle.set_device("gpu:0")
    tensor = paddle.ones([2])
    assert float(tensor.sum().item()) == 2
    print("Paddle GPU:", paddle.get_device())


if __name__ == "__main__":
    main()
