"""A test copy with shops on gets a made-up second shop, kept apart from shop 1."""
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import preview_seed, tenancy
from app.database import Base
from app.models import Customer, User
from app.shop_model import Shop

PREVIEW = {"PUBLIC_PREVIEW_MODE": "true", "RAILWAY_ENVIRONMENT_NAME": "preview", "RAILWAY_PROJECT_ID": "other",
           "MULTI_SHOP_ENABLED": "true"}


class PreviewTestShop(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session() as db:

            db.add(Customer(first_name="Pat", last_name="Sample", shop_id=1))
            db.commit()

    def run_seed(self, env):
        with patch.dict(os.environ, env), patch.object(preview_seed, "SessionLocal", self.Session):
            return preview_seed.seed_test_shop()

    def test_adds_one_mobile_shop_once(self):
        self.assertTrue(self.run_seed(PREVIEW))
        self.assertFalse(self.run_seed(PREVIEW))
        with self.Session() as db, tenancy.all_shops():
            shop = db.query(Shop).filter(Shop.slug == "test-mobile").one()
            self.assertEqual((shop.kind, shop.is_test), ("mobile", True))
            owner = db.query(User).filter(User.username == "test-mobile-owner").one()
            self.assertEqual((owner.shop_id, owner.role), (shop.id, "owner"))
        with patch.dict(os.environ, PREVIEW):
            with self.Session() as db, tenancy.use_shop(shop.id):
                self.assertEqual([c.last_name for c in db.query(Customer).all()], ["Mobiletest"])
            with self.Session() as db, tenancy.use_shop(1):
                self.assertEqual([c.last_name for c in db.query(Customer).all()], ["Sample"])

    def test_not_without_shops_or_outside_preview(self):
        self.assertFalse(self.run_seed({**PREVIEW, "MULTI_SHOP_ENABLED": "false"}))
        self.assertFalse(self.run_seed({**PREVIEW, "RAILWAY_ENVIRONMENT_NAME": "production"}))


if __name__ == "__main__":
    unittest.main()
