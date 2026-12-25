// Extract video frames at given timestamps via AVFoundation (macOS, no ffmpeg).
// Usage: video_frames_bin VIDEO OUTDIR START END STEP|-
// Prints one JSON object: {"frames": [{"t": 0.0, "file": "frame_000001.png"}]}
// STEP "-" means: one frame per second of the whole duration (START/END ignored).
import Foundation
import AVFoundation
import ImageIO
import UniformTypeIdentifiers

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

guard CommandLine.arguments.count >= 4 else {
    fail("usage: video_frames_bin VIDEO OUTDIR START END STEP|-")
}
let videoPath = CommandLine.arguments[1]
let outDir = CommandLine.arguments[2]
let startArg = Double(CommandLine.arguments[3]) ?? 0
let endArg = Double(CommandLine.arguments[4]) ?? 0
let stepArg = CommandLine.arguments[5] == "-" ? 1.0 : (Double(CommandLine.arguments[5]) ?? 1.0)

let url = URL(fileURLWithPath: videoPath)
guard FileManager.default.fileExists(atPath: videoPath) else {
    fail("no such file: \(videoPath)")
}
try? FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)

let asset = AVURLAsset(url: url)
let sem = DispatchSemaphore(value: 0)

Task {
    do {
        let duration = try await asset.load(.duration).seconds
        let end = endArg > 0 ? min(endArg, duration) : duration
        var times: [Double] = []
        var t = max(0, startArg)
        while t <= end + 1e-9 {
            times.append(t)
            t += max(stepArg, 0.01)
        }
        let gen = AVAssetImageGenerator(asset: asset)
        gen.appliesPreferredTrackTransform = true
        gen.requestedTimeToleranceBefore = .zero
        gen.requestedTimeToleranceAfter = .zero
        var frames: [[String: Any]] = []
        var idx = 0
        for time in times {
            let cm = CMTime(seconds: time, preferredTimescale: 600)
            do {
                let cg = try gen.copyCGImage(at: cm, actualTime: nil)
                idx += 1
                let name = String(format: "frame_%06d.png", idx)
                let dst = URL(fileURLWithPath: outDir).appendingPathComponent(name)
                if let dest = CGImageDestinationCreateWithURL(dst as CFURL, UTType.png.identifier as CFString, 1, nil) {
                    CGImageDestinationAddImage(dest, cg, nil)
                    CGImageDestinationFinalize(dest)
                    frames.append(["t": time, "file": name])
                }
            } catch {
                // frame outside decodable range — skip
            }
        }
        let data = try JSONSerialization.data(withJSONObject: ["frames": frames], options: [])
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write("\n".data(using: .utf8)!)
    } catch {
        fail("video_frames: \(error)")
    }
    sem.signal()
}
sem.wait()
