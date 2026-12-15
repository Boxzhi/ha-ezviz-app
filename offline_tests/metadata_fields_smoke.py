"""Isolated parser regression: documented CN metadata fields; no network or HA."""
import ast
import re
from collections.abc import Mapping
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "custom_components/ezviz_app/cn_client.py"
names = {"normalize_resources", "_metadata_text", "_metadata_image", "camera_metadata"}
module = ast.parse(path.read_text())
module.body = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
ns = {"re": re, "Mapping": Mapping}
exec(compile(module, str(path), "exec"), ns)
parse = ns["camera_metadata"]
rows = [{"deviceSerial": "TEST0001", "resourceId": "r1", "model": "H8"}, {"deviceSerial": "TEST0002", "resourceId": "r2"}, {"deviceSerial": "TEST0003", "resourceId": "r3"}]
result = parse({"resources": rows, "deviceInfos": [
    {"deviceSerial": "TEST0001", "deviceType": "CS-H8-V100-1J5WKFL", "version": "V5.3.0 build 211023"},
    {"deviceSerial": "TEST0002", "deviceType": "BasicVideo", "version": "not firmware"},
    {"deviceSerial": "OTHER", "resourceId": "r2", "deviceType": "CS-H3-WRONG"},
    {"deviceSerial": "TEST0003", "deviceModel": "CS-EXAMPLE", "firmwareVersion": "V1.2.3"}],
    "productInfos": {"r1": {"devicePicUrl": "https://example.invalid/product.webp"}, "r2": {"deviceSerial": "OTHER", "devicePicUrl": "https://example.invalid/wrong.webp"}}})
assert result[0]["model"] == "CS-H8-V100-1J5WKFL", result[0]
assert result[0]["sw_version"] == "V5.3.0 build 211023", result[0]
assert result[0]["product_image"] == "https://example.invalid/product.webp", result[0]
assert not any(k in result[1] for k in ("model", "sw_version", "product_image")), result[1]
assert result[2]["model"] == "CS-EXAMPLE" and result[2]["sw_version"] == "V1.2.3", result[2]
print("PASS full model, firmware, product image, identity isolation, generic type rejection, legacy metadata")
