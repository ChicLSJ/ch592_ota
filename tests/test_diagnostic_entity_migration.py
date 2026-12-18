import ast
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1] / "custom_components/ch592_ota"


class Disabler(Enum):
    INTEGRATION = "integration"


class EntityRegistry:
    def __init__(self, entries):
        self.entries = entries
        self.updates = []

    def async_get_entity_id(self, platform, domain, unique_id):
        return unique_id if unique_id in self.entries else None

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def async_update_entity(self, entity_id, **changes):
        self.updates.append((entity_id, changes))
        for key, value in changes.items():
            setattr(self.entries[entity_id], key, value)


def migration_function():
    tree = ast.parse((ROOT / "__init__.py").read_text())
    node = next(
        item for item in tree.body
        if isinstance(item, ast.AsyncFunctionDef)
        and item.name == "async_migrate_entry"
    )
    namespace = {
        "HomeAssistant": object,
        "ConfigEntry": object,
        "CONF_ADDRESS": "address",
        "DOMAIN": "ch592_ota",
        "LEGACY_DIAGNOSTIC_KEYS": "quality gap noise adc_min adc_max threshold".split(),
        "er": SimpleNamespace(
            async_get=lambda hass: hass.registry,
            RegistryEntryDisabler=SimpleNamespace(INTEGRATION=Disabler.INTEGRATION),
        ),
    }
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(module, "__init__.py", "exec"), namespace)
    return namespace["async_migrate_entry"]


class DiagnosticEntityMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_migrates_hidden_detail_entities_to_disabled_list(self):
        address = "00:11:22:33:44:55"
        keys = "quality gap noise adc_min adc_max threshold".split()
        entries = {
            f"{address}_{key}": SimpleNamespace(
                hidden_by="integration", disabled_by=None
            )
            for key in keys
        }
        unrelated_id = f"{address}_cal_status"
        entries[unrelated_id] = SimpleNamespace(hidden_by=None, disabled_by=None)
        registry = EntityRegistry(entries)
        updated_entries = []

        def update_entry(config_entry, **changes):
            updated_entries.append(changes)
            for key, value in changes.items():
                setattr(config_entry, key, value)

        hass = SimpleNamespace(
            registry=registry,
            config_entries=SimpleNamespace(
                async_update_entry=update_entry
            ),
        )
        entry = SimpleNamespace(version=2, data={"address": address})

        migrated = await migration_function()(hass, entry)

        self.assertTrue(migrated)
        self.assertEqual(entry.version, 3)
        self.assertEqual(updated_entries, [{"version": 3}])
        self.assertEqual(len(registry.updates), len(keys))
        for key in keys:
            entity = entries[f"{address}_{key}"]
            self.assertIsNone(entity.hidden_by)
            self.assertEqual(entity.disabled_by, Disabler.INTEGRATION)
        self.assertIsNone(entries[unrelated_id].disabled_by)

    async def test_rejects_config_entry_from_future_version(self):
        hass = SimpleNamespace()
        entry = SimpleNamespace(version=4, data={})

        migrated = await migration_function()(hass, entry)

        self.assertFalse(migrated)


if __name__ == "__main__":
    unittest.main()
