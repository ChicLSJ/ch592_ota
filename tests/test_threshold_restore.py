import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1] / "custom_components/ch592_ota"


class Entity:
    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, callback):
        self.remove_callback = callback

    def async_write_ha_state(self):
        pass


class NumberEntity(Entity):
    pass


class RestoreEntity(Entity):
    async def async_get_last_state(self):
        return self.last_state


class Coordinator:
    address = "00:11:22:33:44:55"

    def __init__(self, threshold=None):
        self.data = {"threshold_target": None, "threshold": threshold}

    def set_threshold_target(self, value):
        self.data["threshold_target"] = value

    def async_add_listener(self, callback):
        return lambda: None


def threshold_entity_class():
    tree = ast.parse((ROOT / "number.py").read_text())
    node = next(
        item for item in tree.body
        if isinstance(item, ast.ClassDef) and item.name == "Ch592ThresholdNumber"
    )
    namespace = {
        "NumberEntity": NumberEntity,
        "RestoreEntity": RestoreEntity,
        "Ch592OtaCoordinator": object,
        "EntityCategory": SimpleNamespace(CONFIG="config"),
        "NumberMode": SimpleNamespace(BOX="box"),
        "THRESHOLD_DEFAULT": 100,
        "THRESHOLD_MIN": 20,
        "THRESHOLD_MAX": 2000,
        "build_device_info": lambda coordinator: None,
    }
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(module, "number.py", "exec"), namespace)
    return namespace["Ch592ThresholdNumber"]


class ThresholdDraftRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_restores_explicit_saved_draft(self):
        entity_type = threshold_entity_class()
        entity = entity_type(Coordinator(threshold=300))
        entity.last_state = SimpleNamespace(
            attributes={"threshold_target": 50, "device_threshold": 300}
        )

        await entity.async_added_to_hass()

        self.assertEqual(entity.coordinator.data["threshold_target"], 50)
        self.assertEqual(entity.native_value, 50)
        self.assertEqual(entity.extra_state_attributes["threshold_target"], 50)

    async def test_does_not_restore_legacy_display_value_as_draft(self):
        entity_type = threshold_entity_class()
        entity = entity_type(Coordinator())
        entity.last_state = SimpleNamespace(attributes={"device_threshold": 300})

        await entity.async_added_to_hass()
        entity.coordinator.data["threshold"] = 300

        self.assertIsNone(entity.coordinator.data["threshold_target"])
        self.assertEqual(entity.native_value, 300)

    async def test_ignores_out_of_range_saved_draft(self):
        entity_type = threshold_entity_class()
        entity = entity_type(Coordinator(threshold=300))
        entity.last_state = SimpleNamespace(attributes={"threshold_target": 5000})

        await entity.async_added_to_hass()

        self.assertIsNone(entity.coordinator.data["threshold_target"])
        self.assertEqual(entity.native_value, 300)


if __name__ == "__main__":
    unittest.main()
