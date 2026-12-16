"""Endpoint worker entry point: ``python -m endpoint_worker``."""

from __future__ import annotations

import logging

import boto3

from pytidb.ext.mcp.store import MetaStore, connect_meta_client

from .aws import AwsClient
from .config import load_settings
from .worker import EndpointWorker, install_signal_handlers


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = load_settings()
    # Connect as the worker's own least-privilege DB user (settings.tidb_*),
    # never the connect_meta_client() root/127.0.0.1 fallback (PE8).
    client = connect_meta_client(
        host=settings.tidb_host,
        port=settings.tidb_port,
        username=settings.tidb_username,
        password=settings.tidb_password,
        database=settings.tidb_database,
    )
    meta = MetaStore(client, region=settings.region)
    ec2 = boto3.client("ec2", region_name=settings.region)
    aws = AwsClient(ec2)
    worker = EndpointWorker(settings=settings, meta=meta, aws=aws)
    install_signal_handlers(worker)
    worker.run()


if __name__ == "__main__":
    main()
