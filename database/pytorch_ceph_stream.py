"""
从 Ceph RGW（S3 兼容）流式读取对象字节，供训练「边读边练」参考。

- 不经过本地整文件落盘：使用 `GetObject` 的 `Body.read(chunk_size)` 分块拉取。
- 单文件按 chunk 迭代可用于自定义解码；生产级大数据集常见组合是 **WebDataset / TorchData / fsspec+s3fs**
  （s3fs 需配置与 boto 一致的 `endpoint_url`）。

依赖：本项目已有 `boto3`；若使用下方 PyTorch Dataset，需额外 `pip install torch`。
"""
from __future__ import annotations

from typing import Iterator

from datalake_manager import connect_rgw_from_env, parse_s3_uri


def iter_s3_object_chunks(
    bucket: str,
    key: str,
    chunk_size: int = 8 * 1024 * 1024,
) -> Iterator[bytes]:
    client, _ = connect_rgw_from_env()
    resp = client.get_object(Bucket=bucket, Key=key)
    body = resp["Body"]
    try:
        while True:
            chunk = body.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        body.close()


def iter_s3_uri_chunks(s3_uri: str, chunk_size: int = 8 * 1024 * 1024) -> Iterator[bytes]:
    bucket, key = parse_s3_uri(s3_uri)
    yield from iter_s3_object_chunks(bucket, key, chunk_size)


def ceph_object_chunk_dataset_class():
    """
    返回 `torch.utils.data.IterableDataset` 子类（未安装 torch 时抛 ImportError）。

    每个迭代元素为 **bytes 块**；你在 `collate_fn` 或下游再解 HDF5/npz/图像等。
    多 worker 时请为每个 worker 分配 **不同的 s3_uri**（或自行在 key 空间分片）。
    """
    import torch
    from torch.utils.data import IterableDataset

    class CephObjectByteChunksDataset(IterableDataset):
        def __init__(self, s3_uri: str, chunk_size: int = 8 * 1024 * 1024):
            super().__init__()
            self.s3_uri = s3_uri
            self.chunk_size = chunk_size

        def __iter__(self):
            for chunk in iter_s3_uri_chunks(self.s3_uri, self.chunk_size):
                yield chunk

    return CephObjectByteChunksDataset


def make_ceph_chunk_dataset(s3_uri: str, chunk_size: int = 8 * 1024 * 1024):
    """便捷工厂：`dataset = make_ceph_chunk_dataset("s3://bucket/path/to/file.bin")`"""
    cls = ceph_object_chunk_dataset_class()
    return cls(s3_uri, chunk_size)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("用法: python pytorch_ceph_stream.py s3://bucket/key")
        sys.exit(1)
    uri = sys.argv[1]
    n = 0
    for i, ch in enumerate(iter_s3_uri_chunks(uri, chunk_size=1024 * 1024)):
        n += len(ch)
        if i == 0:
            print(f"首块 {len(ch)} 字节，累计…", flush=True)
    print(f"共读取约 {n} 字节（整对象流式累加）")
