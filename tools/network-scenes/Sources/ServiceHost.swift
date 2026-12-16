import Foundation
import Darwin

let arguments = Array(CommandLine.arguments.dropFirst())
guard let executable = arguments.first, executable.hasPrefix("/") else {
  FileHandle.standardError.write(Data(L("后台组件缺少启动参数。\n").utf8))
  exit(2)
}
let child = Process()
child.executableURL = URL(fileURLWithPath: executable)
child.arguments = Array(arguments.dropFirst())
child.standardInput = FileHandle.nullDevice
child.terminationHandler = { process in
  exit(process.terminationReason == .exit ? process.terminationStatus : 128 + process.terminationStatus)
}
var signalSources: [DispatchSourceSignal] = []
for number in [SIGTERM, SIGINT] {
  signal(number, SIG_IGN)
  let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
  source.setEventHandler {
    if child.isRunning { kill(child.processIdentifier, number) }
  }
  source.resume()
  signalSources.append(source)
}
do {
  try child.run()
  dispatchMain()
} catch {
  FileHandle.standardError.write(Data(L("后台组件启动失败。\n").utf8))
  exit(1)
}
