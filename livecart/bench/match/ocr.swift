// Read the text in each product photo with the Mac's built-in reader, offline.
//
//     swift livecart/bench/match/ocr.swift PHOTOS_DIR
//
// Writes PHOTOS_DIR/text.json: photo -> lines of text. A stand-in for the blueprint's
// Florence-2; anything that writes the same file can replace it.
import Foundation
import Vision

let dir = URL(fileURLWithPath: CommandLine.arguments[1])
let files = try FileManager.default.contentsOfDirectory(atPath: dir.path).filter { $0.hasSuffix(".jpg") }.sorted()
var out: [String: [String]] = [:]
for file in files {
    var lines: Set<String> = []
    for turn in [CGImagePropertyOrientation.up, .right, .down, .left] {  // products lie any way round
        let request = VNRecognizeTextRequest()
        request.revision = VNRecognizeTextRequestRevision3
        request.recognitionLanguages = ["en-US"]
        request.usesLanguageCorrection = false  // it would "fix" model numbers
        try VNImageRequestHandler(url: dir.appendingPathComponent(file), orientation: turn).perform([request])
        for line in request.results ?? [] {
            if let best = line.topCandidates(1).first, best.confidence >= 0.3 { lines.insert(best.string) }
        }
    }
    out[file] = lines.sorted()
}
let encoder = JSONEncoder()
encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
try encoder.encode(out).write(to: dir.appendingPathComponent("text.json"))
print(files.count, "photos read,", out.values.filter { !$0.isEmpty }.count, "with text")
