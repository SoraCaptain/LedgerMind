"""Category tools."""

import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.category import Category


def _sess() -> Session:
    return SessionLocal()


@tool
def create_category_tool(name: str, cat_type: str, user_id: int | None = None, config: RunnableConfig | None = None) -> str:
    """Create a new spending/income/transfer category. Pass user_id for per-user categories."""
    db = _sess()
    try:
        existing = db.query(Category).filter(Category.name == name, Category.user_id == user_id).first()
        if existing:
            return json.dumps({"error": f"Category '{name}' already exists"})
        cat = Category(name=name, type=cat_type, user_id=user_id)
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
    """List available categories. When user_id is given, includes user-specific + global categories."""
    db = _sess()
    try:
        q = db.query(Category)
        if user_id is not None:
            q = q.filter((Category.user_id == user_id) | (Category.user_id.is_(None)))
        cats = q.all()
        return json.dumps([{"id": c.id, "name": c.name, "type": c.type} for c in cats], ensure_ascii=False)
    finally:
        db.close()


@tool
def update_category_tool(category_id: int, name: str | None = None, cat_type: str | None = None, config: RunnableConfig | None = None) -> str:
    """Update a category's name or type."""
    db = _sess()
    try:
        cat = db.get(Category, category_id)
        if not cat:
            return json.dumps({"error": "Category not found"})
        if name:
            cat.name = name
        if cat_type:
            cat.type = cat_type
        db.commit()
        return json.dumps({"ok": True})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def delete_category_tool(category_id: int, config: RunnableConfig | None = None) -> str:
    """Delete a category."""
    db = _sess()
    try:
        cat = db.get(Category, category_id)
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
