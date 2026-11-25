"""Request / response models for the admin API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ConnectionBase(BaseModel):
    db_name: str = Field(..., description="Target database name")
    db_type: str = Field("tidb", description="Target database type, e.g. tidb / mysql")
    endpoint: str = Field(..., description="Hostname or IP of the target database")
    port: int = Field(4000, description="TCP port of the target database")
    description: str | None = Field("", description="Human readable description")


class ConnectionCreate(ConnectionBase):
    user_name: str = Field(..., description="Database user used to reach the target")
    password: str = Field(..., description="Password for `user_name`")
    user_description: str = Field("", description="Description for the credential")


class ConnectionUpdate(ConnectionBase):
    pass


class ConnectionOut(ConnectionBase):
    id: int
    sub: str


class ConnectionUserCreate(BaseModel):
    user_name: str
    password: str
    description: str = ""


class ConnectionUserUpdate(BaseModel):
    """Partial update; omit a field (``None``) to leave it unchanged."""

    user_name: str | None = None
    password: str | None = None
    description: str | None = None


class ConnectionUserOut(BaseModel):
    id: int
    pt_id: int
    user_name: str
    description: str | None = ""
    masked_credentials: str = "****"


class ConnectionTestRequest(ConnectionBase):
    user_name: str
    password: str


class ConnectionTestResult(BaseModel):
    ok: bool
    message: str
    server_version: str | None = None


class IdentityOut(BaseModel):
    sub: str
