# Отчёт: сборка APK фикстуры (настоящий тулчейн)

- Артефакт: `app-debug.apk` в КОРНЕ дерева сборки (копия: `build-work/app-debug.apk`)
- Размер: 10281 байт, sha256: `727d0515ce14fe876988062f4fc7dc6bfb9e648cf69ba2c2a00d0c2ea483736d`
- Пакет: `com.example.hello`, label: `hello`, minSdk `21`, targetSdk `34`
- Gradle: `/var/lib/mcp-buildtoolchain/gradle/8.7/bin/gradle`, задача `assembleDebug`, `--no-daemon`
- Android SDK 34: `/var/lib/mcp-buildtoolchain/android-sdk/build-tools/34.0.0` (aapt2, apksigner)

## Проверки

| проверка | результат | detail |
|---|---|---|
| artifact_present | PASS | /tmp/oc-builds/task-1796129250634/app-debug.apk |
| magic_zip | PASS | b'PK\x03\x04' |
| zip_integrity | PASS | OK |
| zip_entry_AndroidManifest | PASS | 9 entries |
| zip_entry_classes.dex | PASS |  |
| zip_signed_entries | PASS | META-INF/com/android/build/gradle/app-metadata.properties, META-INF/CERT.SF, META-INF/CERT.RSA, META-INF/MANIFEST.MF |
| aapt2_badging | PASS | package: name='com.example.hello' versionCode='1' versionName='1.0' platformBuildVersionName='14' platformBuildVersionCo |
| package_com_example_hello | PASS | com.example.hello |
| application_label | PASS | hello |
| target_sdk_34 | PASS | 34 |
| apksigner_verify | PASS | verified |
| signature_v1_v2 | PASS | v1=True v2=True |

Итог: PASSED

## aapt2 dump badging

```
package: name='com.example.hello' versionCode='1' versionName='1.0' platformBuildVersionName='14' platformBuildVersionCode='34' compileSdkVersion='34' compileSdkVersionCodename='14'
sdkVersion:'21'
targetSdkVersion:'34'
application-label:'hello'
application: label='hello' icon=''
application-debuggable
launchable-activity: name='com.example.hello.MainActivity'  label='' icon=''
feature-group: label=''
  uses-feature: name='android.hardware.faketouch'
  uses-implied-feature: name='android.hardware.faketouch' reason='default feature for all apps'
main
supports-screens: 'small' 'normal' 'large' 'xlarge'
supports-any-density: 'true'
locales: '--_--'
densities: '160'
```

## apksigner verify --verbose

```
Verifies
Verified using v1 scheme (JAR signing): true
Verified using v2 scheme (APK Signature Scheme v2): true
Verified using v3 scheme (APK Signature Scheme v3): false
Verified using v3.1 scheme (APK Signature Scheme v3.1): false
Verified using v4 scheme (APK Signature Scheme v4): false
Verified for SourceStamp: false
Number of signers: 1
WARNING: META-INF/com/android/build/gradle/app-metadata.properties not protected by signature. Unauthorized modifications to this JAR entry will not be detected. Delete or move the entry outside of META-INF/.
```

## Как воспроизвести

```bash
bash build-work/build_apk.sh    # gradle assembleDebug -> app-debug.apk в корне
bash build-work/verify_apk.sh   # zip + aapt2 badging + apksigner (лог verify.log)
python3 build-work/check_apk.py # гейт-подобная проверка -> build-work/artifact.json
```
