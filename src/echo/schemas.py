"""Pydantic request/response schemas."""

from pydantic import BaseModel, ConfigDict


class UserCreate(BaseModel):
    username: str
    password: str


class UserCredentials(BaseModel):
    username: str
    password: str


class UserPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class PostPublic(BaseModel):
    id: int
    body: str
    image_url: str | None
    like_count: int


class FeedPost(BaseModel):
    id: int
    author_id: int
    body: str
    image_url: str | None


class DropCreate(BaseModel):
    title: str
    capacity: int


class DropPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    capacity: int
    claimed_count: int
