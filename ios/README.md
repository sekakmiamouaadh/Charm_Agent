# Charm iOS

Open `CharmAgent.xcodeproj` on a Mac with Xcode and select the `CharmAgent` scheme. App sources, widgets, shared code and unit/UI tests are contained in this directory. `project.yml` can regenerate the project with XcodeGen if required.

For simulator validation:

```sh
xcodebuild -project CharmAgent.xcodeproj -scheme CharmAgent -showdestinations
xcodebuild -project CharmAgent.xcodeproj -scheme CharmAgent -destination 'platform=iOS Simulator,name=iPhone 17' test
```

Choose an available simulator from the first command; the device name is an example. Physical-device installation requires your own signing settings and working Apple authentication. Do not commit profiles or credentials. The app's existing backend URL remains configured as before; extraction does not switch installed phones to a local server.

The Home Assistant bridge is canonical in `../bridges/home-assistant/`. Local aliases preserve existing script paths without duplicate implementations. Simulator fixtures live in `scripts/`; install their separate requirements when testing. Existing detailed QA reports are under `../docs/history/ios/` and describe earlier builds, not validation of new backend changes.
