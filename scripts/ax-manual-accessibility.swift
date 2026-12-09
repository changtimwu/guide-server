import ApplicationServices
for a in CommandLine.arguments.dropFirst() {
  guard let pid = Int32(a) else { continue }
  let app = AXUIElementCreateApplication(pid)
  let r1 = AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
  let r2 = AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
  print(pid, "manual:", r1.rawValue, "enhanced:", r2.rawValue)
}
