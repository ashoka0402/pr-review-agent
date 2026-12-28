"""Optional best-effort archive; SQLite remains the authoritative job store."""

import asyncio
import json


class S3Client:
    def __init__(self, settings):
        self.settings = settings
        self.enabled = settings.S3_ENABLED

    async def upload_review(self, job, result):
        if not self.enabled:
            return None

        def upload():
            import boto3
            from botocore.config import Config

            cfg = self.settings
            credentials = {}
            if cfg.AWS_ACCESS_KEY_ID.get_secret_value() and cfg.AWS_SECRET_ACCESS_KEY.get_secret_value():
                credentials = {
                    "aws_access_key_id": cfg.AWS_ACCESS_KEY_ID.get_secret_value(),
                    "aws_secret_access_key": cfg.AWS_SECRET_ACCESS_KEY.get_secret_value(),
                }
            client = boto3.client(
                "s3",
                region_name=cfg.AWS_REGION,
                config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 1}),
                **credentials,
            )
            key = f"{cfg.S3_REVIEWS_PREFIX.rstrip('/')}/{job.installation_id}/{job.repository_id}/{job.pr_number}/{job.head_sha}/{job.id}.json"
            client.put_object(
                Bucket=cfg.S3_BUCKET_NAME,
                Key=key,
                ContentType="application/json",
                ServerSideEncryption="AES256",
                Body=json.dumps(result).encode(),
            )
            return key

        return await asyncio.to_thread(upload)
