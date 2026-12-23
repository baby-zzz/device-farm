"""Puts the code under test on sys.path: shared/ and android-pool/service/ of this checkout. Imported first by every test module."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in (os.path.join(ROOT, "android-pool", "service"), os.path.join(ROOT, "shared"), os.path.dirname(os.path.abspath(__file__))):
    if _d not in sys.path:
        sys.path.insert(0, _d)
SERVICE = os.path.join(ROOT, "android-pool", "service")
SHARED = os.path.join(ROOT, "shared")
# the iOS pool (its service is loaded by file path: the tests do not need it on sys.path)
IOS_POOL = os.path.join(ROOT, "ios-pool")
IOS_SERVICE = os.path.join(IOS_POOL, "service")
IOS_SCRIPTS = os.path.join(IOS_POOL, "scripts")
IOS_DEVICE_WORKER = os.path.join(IOS_POOL, "device-worker")
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
