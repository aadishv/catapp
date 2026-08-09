from __future__ import annotations

from pathlib import Path

import numpy as np
import tensorrt as trt
import torch

_TORCH_DTYPES = {
    np.dtype(np.float32): torch.float32,
    np.dtype(np.float16): torch.float16,
    np.dtype(np.int32): torch.int32,
    np.dtype(np.int64): torch.int64,
    np.dtype(np.int8): torch.int8,
    np.dtype(np.uint8): torch.uint8,
    np.dtype(np.bool_): torch.bool,
}


class TensorRTRunner:
    def __init__(self, engine_path: Path) -> None:
        self.logger = trt.Logger(trt.Logger.WARNING)
        self.runtime = trt.Runtime(self.logger)
        self.engine = self.runtime.deserialize_cuda_engine(engine_path.read_bytes())
        if self.engine is None:
            raise RuntimeError(f"failed to deserialize {engine_path}")
        self.context = self.engine.create_execution_context()
        self.stream = torch.cuda.Stream()
        self.input_names = []
        self.output_names = []
        for index in range(self.engine.num_io_tensors):
            name = self.engine.get_tensor_name(index)
            mode = self.engine.get_tensor_mode(name)
            (self.input_names if mode == trt.TensorIOMode.INPUT else self.output_names).append(name)
        if self.input_names != ["pixel_values"] or self.output_names != ["image_embeds"]:
            raise RuntimeError(f"unexpected engine IO: {self.input_names=} {self.output_names=}")

    def _bind(self, device_input: torch.Tensor) -> torch.Tensor:
        self.context.set_input_shape("pixel_values", tuple(device_input.shape))
        output_shape = tuple(self.context.get_tensor_shape("image_embeds"))
        output_dtype = _TORCH_DTYPES[np.dtype(trt.nptype(self.engine.get_tensor_dtype("image_embeds")))]
        output = torch.empty(output_shape, device="cuda", dtype=output_dtype)
        self.context.set_tensor_address("pixel_values", device_input.data_ptr())
        self.context.set_tensor_address("image_embeds", output.data_ptr())
        return output

    def _execute(self) -> None:
        if not self.context.execute_async_v3(self.stream.cuda_stream):
            raise RuntimeError("TensorRT execution failed")

    def infer(self, host_input: np.ndarray | torch.Tensor) -> torch.Tensor:
        if isinstance(host_input, np.ndarray):
            tensor = torch.from_numpy(np.ascontiguousarray(host_input))
        else:
            tensor = host_input.contiguous()
        device_input = tensor.to(device="cuda", non_blocking=False)
        output = self._bind(device_input)
        with torch.cuda.stream(self.stream):
            self._execute()
        self.stream.synchronize()
        return output

    def benchmark(self, host_input: np.ndarray, iterations: int, warmup: int = 20) -> dict[str, float | int]:
        device_input = torch.from_numpy(np.ascontiguousarray(host_input)).to(device="cuda")
        output = self._bind(device_input)
        with torch.cuda.stream(self.stream):
            for _ in range(warmup):
                self._execute()
        self.stream.synchronize()
        start = torch.cuda.Event(enable_timing=True)
        end = torch.cuda.Event(enable_timing=True)
        with torch.cuda.stream(self.stream):
            start.record(self.stream)
            for _ in range(iterations):
                self._execute()
            end.record(self.stream)
        end.synchronize()
        elapsed_ms = start.elapsed_time(end)
        # Keep allocations alive until all work is complete.
        _ = output, device_input
        return {
            "batch": int(host_input.shape[0]),
            "iterations": iterations,
            "elapsed_seconds": elapsed_ms / 1000.0,
            "latency_ms_per_batch": elapsed_ms / iterations,
            "images_per_second": host_input.shape[0] * iterations / (elapsed_ms / 1000.0),
        }
