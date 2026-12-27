"""
Pydantic schemas — these define exactly what the API accepts and returns.
FastAPI uses these for automatic request validation and for generating the
live OpenAPI docs at /docs.
"""
import datetime
from typing import Annotated, List, Optional
from pydantic import BaseModel, BeforeValidator, ConfigDict, EmailStr, Field

# Text columns can hold NULL; send guests an empty string instead.
Text = Annotated[str, BeforeValidator(lambda v: v or "")]


# ---------- Auth ----------

class SignupRequest(BaseModel):
    organization_name: str = Field(..., min_length=1, max_length=200)
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=200)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(..., min_length=8, max_length=200)


class MessageResponse(BaseModel):
    message: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    organization_id: int
    organization_name: str


# ---------- Facility ----------
# Lengths match the database columns: Postgres rejects longer values.

SLUG = r"^[a-z0-9-]+$"
FACILITY_TYPES = "^(mall|church|government|hotel|hospital|school|transit|museum|venue|office)$"


class FacilityUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    subtitle: Optional[str] = Field(None, max_length=200)
    tagline: Optional[str] = Field(None, max_length=2000)
    receptionist: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=300)
    hours: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=60)
    city: Optional[str] = Field(None, max_length=120)
    country: Optional[str] = Field(None, max_length=120)
    category: Optional[str] = Field(None, max_length=60)
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    template_type: Optional[str] = Field(None, pattern=FACILITY_TYPES)
    language: Optional[str] = Field(None, max_length=20, pattern="^[A-Za-z-]*$")


class FacilityCreate(FacilityUpdate):
    slug: str = Field(..., min_length=1, max_length=120, pattern=SLUG)
    name: str = Field(..., min_length=1, max_length=200)


class FacilityOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    slug: str
    name: str
    subtitle: Text = ""
    tagline: Text = ""
    receptionist: Text = ""
    address: Text = ""
    hours: Text = ""
    phone: Text = ""
    city: Text = ""
    country: Text = ""
    category: Text = ""
    lat: Optional[float]
    lng: Optional[float]
    template_type: Optional[str]
    language: Text = ""


# ---------- Directory items ----------

class DirectoryItemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    category: Optional[str] = Field(None, pattern="^(people|rooms|places)$")
    floor: Optional[str] = Field(None, max_length=60)
    room: Optional[str] = Field(None, max_length=60)
    description: Optional[str] = Field(None, max_length=4000)
    status: Optional[str] = Field(None, max_length=20)
    icon: Optional[str] = Field(None, max_length=40)
    shop_type: Optional[str] = Field(None, max_length=80)
    hours: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=60)
    directions: Optional[str] = Field(None, max_length=4000)


class DirectoryItemCreate(DirectoryItemUpdate):
    name: str = Field(..., min_length=1, max_length=200)
    category: str = Field("places", pattern="^(people|rooms|places)$")


class DirectoryItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    facility_id: int
    name: str
    category: str
    floor: Text = ""
    room: Text = ""
    description: Text = ""
    status: Optional[str]
    icon: Text = ""
    shop_type: Text = ""
    hours: Text = ""
    phone: Text = ""
    directions: Text = ""


class BulkImport(BaseModel):
    items: List[DirectoryItemCreate] = Field(..., min_length=1, max_length=2000)


class BulkResult(BaseModel):
    added: int
    skipped: int  # already in the directory: same name, floor and unit


# ---------- Goods ----------

class ProductUpdate(BaseModel):
    directory_item_id: Optional[int] = None
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    price: Optional[str] = Field(None, max_length=40)
    shelf: Optional[str] = Field(None, max_length=120)
    in_stock: Optional[bool] = None


class ProductIn(BaseModel):
    directory_item_id: int  # the shop that sells it
    name: str = Field(..., min_length=1, max_length=200)
    price: str = Field("", max_length=40)
    shelf: str = Field("", max_length=120)
    in_stock: bool = True


class ProductOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    directory_item_id: int
    name: str
    price: Text = ""
    shelf: Text = ""
    in_stock: bool


class ProductBulk(BaseModel):
    items: List[ProductIn] = Field(..., min_length=1, max_length=2000)


class ProductBulkResult(BaseModel):
    added: int
    updated: int


# ---------- Staff ----------

class StaffUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    role: Optional[str] = Field(None, max_length=150)
    department: Optional[str] = Field(None, max_length=150)
    dest_directory_item_id: Optional[int] = None
    phone: Optional[str] = Field(None, max_length=60)
    email: Optional[str] = Field(None, max_length=255)
    hours: Optional[str] = Field(None, max_length=200)
    handles: Optional[List[str]] = None
    today_status: Optional[str] = Field(None, pattern="^(in|remote|out)$")


class StaffCreate(StaffUpdate):
    name: str = Field(..., min_length=1, max_length=200)
    handles: List[str] = []
    today_status: str = Field("in", pattern="^(in|remote|out)$")


class StaffOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    facility_id: int
    name: str
    role: Text = ""
    department: Text = ""
    dest_directory_item_id: Optional[int]
    phone: Text = ""
    email: Text = ""
    hours: Text = ""
    handles: List[str]
    today_status: str


# ---------- Updates (events and news) and guides ----------

class HappeningCreate(BaseModel):
    type: str = Field("event", pattern="^(event|news|construction|tender)$")
    title: str = Field(..., min_length=1, max_length=300)
    date: str = Field("", max_length=120)
    description: str = Field("", max_length=4000)


class HappeningOut(HappeningCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int


class GuideCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    category: str = Field("", max_length=80)
    description: str = Field("", max_length=4000)


class GuideOut(GuideCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int


# ---------- Cautions ----------

class CautionCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    area: str = Field("", max_length=150)
    description: str = Field("", max_length=4000)


class CautionOut(BaseModel):
    id: int
    facility_id: int
    title: str
    area: str
    description: str
    created_at: datetime.datetime

    class Config:
        from_attributes = True
