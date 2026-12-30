"""Pydantic request/response schemas."""

from pydantic import BaseModel, ConfigDict, Field


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(max_length=128)


class UserCredentials(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(max_length=128)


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


class PostBatchRequest(BaseModel):
    ids: list[int]


class DropCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    capacity: int = Field(gt=0)


class DropPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    capacity: int
    claimed_count: int
