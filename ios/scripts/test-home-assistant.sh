#!/bin/bash
# No HA server, account, Apple signing key, or physical device is used.
set -euo pipefail
cd "$(dirname "$0")/../.."
mkdir -p artifacts/codemagic
xcrun simctl list devices available --json > artifacts/codemagic/simulators.json
SIMULATOR_ID=$(python3 - <<'PY'
import json, re
from pathlib import Path
devices = json.loads(Path('artifacts/codemagic/simulators.json').read_text())['devices']
runtimes = sorted((key for key in devices if '.iOS-' in key),
                  key=lambda key: tuple(map(int, re.findall(r'\d+', key))), reverse=True)
phones = [row for runtime in runtimes for row in devices[runtime]
          if row.get('isAvailable') and row['name'].startswith('iPhone')]
if not phones:
    raise SystemExit('No available iPhone simulator runtime on this build machine.')
print(phones[0]['udid'])
PY
)
xcodebuild test \
  -project ios/CharmAgent.xcodeproj \
  -scheme CharmAgent \
  -destination "platform=iOS Simulator,id=$SIMULATOR_ID" \
  -only-testing:CharmAgentTests/HomeAssistantTests \
  -parallel-testing-enabled NO \
  -resultBundlePath artifacts/codemagic/HomeAssistantTests.xcresult \
  -derivedDataPath artifacts/codemagic/SimulatorData \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO \
  2>&1 | tee artifacts/codemagic/home-assistant-tests.log
