// ScreenCaptureKit audio-only capture → stdout raw PCM s16le mono.
// Usage: swift ListenSystemAudio.swift [sampleRate]
// Requires macOS Screen Recording permission for the parent process (Terminal / la).

import Foundation
import ScreenCaptureKit
import AVFoundation
import CoreMedia

let sampleRateArg = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "16000"
let sampleRate = Int(sampleRateArg) ?? 16000

class AudioStreamer: NSObject, SCStreamOutput, SCStreamDelegate {
    let stdoutHandle = FileHandle.standardOutput
    var converter: AVAudioConverter?
    let outFormat: AVAudioFormat

    override init() {
        self.outFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(sampleRate),
            channels: 1,
            interleaved: true
        )!
        super.init()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio else { return }
        guard let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer) else { return }
        guard let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc) else { return }
        var asbd = asbdPtr.pointee

        var blockBuffer: CMBlockBuffer?
        var audioBufferList = AudioBufferList()
        CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer,
            bufferListSizeNeededOut: nil,
            bufferListOut: &audioBufferList,
            bufferListSize: MemoryLayout<AudioBufferList>.size,
            blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil,
            flags: 0,
            blockBufferOut: &blockBuffer
        )

        guard let inFormat = AVAudioFormat(streamDescription: &asbd) else { return }
        if converter == nil {
            converter = AVAudioConverter(from: inFormat, to: outFormat)
        }
        guard let converter = converter else { return }

        let frames = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: inFormat, frameCapacity: frames) else { return }
        inBuf.frameLength = frames
        if let dst = inBuf.mutableAudioBufferList.pointee.mBuffers.mData,
           let src = audioBufferList.mBuffers.mData {
            memcpy(dst, src, Int(audioBufferList.mBuffers.mDataByteSize))
        }

        let ratio = outFormat.sampleRate / max(inFormat.sampleRate, 1)
        let outFrames = AVAudioFrameCount(Double(frames) * ratio) + 32
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: outFrames) else { return }
        var error: NSError?
        let inputBlock: AVAudioConverterInputBlock = { _, outStatus in
            outStatus.pointee = .haveData
            return inBuf
        }
        converter.convert(to: outBuf, error: &error, withInputFrom: inputBlock)
        if error != nil { return }
        guard let ch = outBuf.int16ChannelData else { return }
        let count = Int(outBuf.frameLength)
        let data = Data(bytes: ch[0], count: count * MemoryLayout<Int16>.size)
        stdoutHandle.write(data)
    }
}

let semaphore = DispatchSemaphore(value: 0)

SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) { content, error in
    if let error = error {
        fputs("ScreenCaptureKit error: \(error)\n", stderr)
        exit(2)
    }
    guard let display = content?.displays.first else {
        fputs("no display\n", stderr)
        exit(1)
    }
    let filter = SCContentFilter(display: display, excludingWindows: [])
    let config = SCStreamConfiguration()
    config.capturesAudio = true
    config.excludesCurrentProcessAudio = true
    config.sampleRate = sampleRate
    config.channelCount = 1
    config.width = 2
    config.height = 2
    config.minimumFrameInterval = CMTime(value: 1, timescale: 1)

    let streamer = AudioStreamer()
    do {
        let stream = SCStream(filter: filter, configuration: config, delegate: streamer)
        try stream.addStreamOutput(streamer, type: .audio, sampleHandlerQueue: DispatchQueue.global(qos: .userInteractive))
        stream.startCapture { err in
            if let err = err {
                fputs("startCapture error: \(err)\n", stderr)
                exit(3)
            }
            fputs("listen-system-audio: capturing sampleRate=\(sampleRate)\n", stderr)
        }
    } catch {
        fputs("stream setup error: \(error)\n", stderr)
        exit(4)
    }
}

// Keep process alive
while true {
    Thread.sleep(forTimeInterval: 3600)
}
