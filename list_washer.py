
import requests
import json
import os

# Home Assistant configuration
HA_URL = "http://192.168.1.175:8123"
HA_TOKEN = os.environ.get("HA_TOKEN")

if not HA_TOKEN:
    raise RuntimeError("Set the HA_TOKEN environment variable first")

headers = {
    "Authorization": f"Bearer {HA_TOKEN}",
    "Content-Type": "application/json"
}

# Retrieve all HA entity states
response = requests.get(
    f"{HA_URL}/api/states",
    headers=headers,
    timeout=15
)

response.raise_for_status()
entities = response.json()

# Find washer-related entities
washer_entities = [
    entity for entity in entities
    if "washer" in entity["entity_id"].lower()
    or "washer" in entity["attributes"].get("friendly_name", "").lower()
    or "thinQ" in entity["attributes"].get("friendly_name", "")
]

print(f"\nFound {len(washer_entities)} washer entities\n")
print("=" * 70)

for entity in washer_entities:
    print(f"\nEntity: {entity['entity_id']}")
    print(f"State:  {entity['state']}")
    print("Attributes:")

    for key, value in entity["attributes"].items():
        print(f"  {key}: {value}")

    print("-" * 70)

# Also save complete results to JSON
with open("washer_status.json", "w") as f:
    json.dump(washer_entities, f, indent=4)

print("\nComplete results saved to washer_status.json")

