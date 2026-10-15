# Build an iPhone IPA with Codemagic

The repository-root `codemagic.yaml` defines **Charm iPhone IPA for iLoader**
(`ios-unsigned-ipa`). It builds the native app and its voice widget in Release
configuration for physical iPhones, then packages an unsigned IPA. Swift Package
Manager resolves the project's LiveKit and WebRTC dependencies during the archive.
No Apple account, signing key, certificate, or provisioning profile is required
in Codemagic for this workflow.

## Start a build

1. Open the `sekakmiamouaadh/Charm_Agent` application in Codemagic.
2. Select `main` and click **Check for configuration files**.
3. Select **Charm iPhone IPA for iLoader** and start a build.
4. After the build succeeds, download `Charm-<version>-<build>-unsigned.ipa`
   from the build artifacts. `build-info.txt` records its source commit, version,
   and SHA-256; `xcodebuild.log` is available for diagnosing compilation failures.
5. Import the IPA into [iLoader](https://iloader.app/) on your computer and use
   iLoader to sign and install it on your connected iPhone. Complete Apple sign-in
   inside iLoader. The unsigned IPA cannot be installed directly on the phone.

The app requires iOS 17 or later. Keep the embedded voice widget when signing
if you want its Live Activity features. Availability of signing capabilities and
the need to refresh the installed app depend on your Apple account and sideloader.
Verify the app's login, voice, and Live Activity behavior on the phone after
installation. A successful archive alone does not verify those runtime features.

This workflow preserves the app's checked-in version/build numbers and production
Release backend configuration. It has no automatic build triggers or TestFlight
publishing. Start builds manually to control build-minute usage. TestFlight
requires a separate signed distribution workflow and Apple Developer setup.

The first cloud build is the compilation check: Linux cannot run Xcode. Local
YAML/shell validation does not establish that a new app archive succeeds.

References: [Codemagic native iOS guide](https://docs.codemagic.io/yaml-quick-start/building-a-native-ios-app/)
and [iLoader source](https://github.com/nab138/iloader).
