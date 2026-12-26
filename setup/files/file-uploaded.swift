// Has every file given reached its cloud (OneDrive, iCloud)? Exit 0 yes, 1 not yet, 2 the cloud refused one.
// OneDrive says "uploaded" even for a file it refused (seen with a full account), so the error decides first.
import Foundation
var code: Int32 = 0
for p in CommandLine.arguments.dropFirst() {
  let v = try? URL(fileURLWithPath: p).resourceValues(forKeys: [.ubiquitousItemIsUploadedKey, .ubiquitousItemIsUploadingKey, .ubiquitousItemUploadingErrorKey])
  if let e = v?.ubiquitousItemUploadingError { print("\(e)".prefix(300)); exit(2) }
  if v?.ubiquitousItemIsUploaded != true || v?.ubiquitousItemIsUploading == true { code = 1 }
}
exit(code)
