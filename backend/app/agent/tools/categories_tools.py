"""Category tools."""

import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.category import Category, CategoryType


def _sess() -> Session:
    return SessionLocal()


@tool
def create_category_tool(name: str, cat_type: str, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Create a new spending/income/transfer category. Pass user_id for per-user categories."""
    db = _sess()
    try:
        if user_id is None:
            return json.dumps({"error": "user_id is required"})
        owner_id = user_id
        existing = db.query(Category).filter(Category.name == name, Category.user_id == owner_id).first()
        if existing:
            return json.dumps({"error": f"Category '{name}' already exists"})
        cat = Category(name=name, type=cat_type, user_id=owner_id)
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return json.dumps({"ok": True, "category_id": cat.id, "name": cat.name})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_categories_tool(user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """List a user's categories."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        cats = db.query(Category).filter(Category.user_id == user_id).all()
        return json.dumps([{"id": c.id, "name": c.name, "type": c.type} for c in cats], ensure_ascii=False)
    finally:
        db.close()


@tool
def update_category_tool(category_id: int, name: str | None = None, cat_type: str | None = None, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Update a category's name or type. Only categories owned by user_id can
    be updated. Error JSON for: unknown id, invalid cat_type (must be
    expense/income/transfer/adjustment), or a name another category holds."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        cat = db.query(Category).filter(Category.id == category_id, Category.user_id == user_id).first()
        if not cat:
            return json.dumps({"error": "Category not found"})
        if cat_type:
            if cat_type not in CategoryType._value2member_map_:
                return json.dumps({"error": f"Invalid type '{cat_type}'. Must be one of expense/income/transfer/adjustment"})
            cat.type = cat_type
        if name:
            dup = db.query(Category).filter(
                Category.name == name, Category.user_id == user_id, Category.id != category_id
            ).first()
            if dup:
                return json.dumps({"error": f"Category '{name}' already exists"})
            cat.name = name
        db.commit()
        db.refresh(cat)
        return json.dumps({"ok": True, "name": cat.name, "type": cat.type}, ensure_ascii=False)
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def delete_category_tool(category_id: int, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Delete a category. Only categories owned by user_id can be deleted."""
    if user_id is None:
        return json.dumps({"error": "user_id is required"})
    db = _sess()
    try:
        cat = db.query(Category).filter(Category.id == category_id, Category.user_id == user_id).first()
        if not cat:
            return json.dumps({"error": "Category not found"})
        db.delete(cat)
        db.commit()
        return json.dumps({"ok": True})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()
