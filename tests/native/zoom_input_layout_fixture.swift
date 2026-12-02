// 제품 helper와 같은 모듈에 컴파일한다. HAL 장치 대신 소유권이 명확한 합성 메모리만 넘긴다.
private func fixturePCM(_ channels: UInt32, bits: UInt32 = 32, float: Bool = true,
                        planar: Bool = false, rate: Double = 48000) -> AudioStreamBasicDescription {
    var flags = kAudioFormatFlagIsPacked | (float ? kAudioFormatFlagIsFloat : kAudioFormatFlagIsSignedInteger)
    if planar { flags |= kAudioFormatFlagIsNonInterleaved }
    let stride = (bits / 8) * (planar ? 1 : channels)
    return AudioStreamBasicDescription(mSampleRate: rate, mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: flags, mBytesPerPacket: stride, mFramesPerPacket: 1,
        mBytesPerFrame: stride, mChannelsPerFrame: channels, mBitsPerChannel: bits, mReserved: 0)
}

private func fixtureBytes<T>(_ values: [T]) -> Data {
    values.withUnsafeBytes { Data($0) }
}

private func withFixtureBuffers<T>(_ buffers: [(Int, Data)],
        _ body: (UnsafePointer<AudioBufferList>) throws -> T) rethrows -> T {
    let list = AudioBufferList.allocate(maximumBuffers: buffers.count)
    defer { list.unsafeMutablePointer.deallocate() }
    list.unsafeMutablePointer.pointee.mNumberBuffers = UInt32(buffers.count)
    var allocations: [UnsafeMutableRawPointer] = []
    defer { allocations.forEach { $0.deallocate() } }
    for (index, item) in buffers.enumerated() {
        let (channels, data) = item
        let memory = UnsafeMutableRawPointer.allocate(byteCount: max(1, data.count), alignment: 16)
        allocations.append(memory)
        data.copyBytes(to: UnsafeMutableRawBufferPointer(start: memory, count: data.count))
        list[index] = AudioBuffer(mNumberChannels: UInt32(channels),
                                  mDataByteSize: UInt32(data.count), mData: memory)
    }
    return try body(list.unsafePointer)
}

private func fixtureFrame(_ layout: TapInputLayout, _ buffers: [(Int, Data)]) throws -> AVAudioPCMBuffer? {
    try withFixtureBuffers(buffers) { try copyTapFrame($0, layout: layout) }
}

private func fixtureCheck(_ buffer: AVAudioPCMBuffer?, _ expected: [[Float]]) {
    guard let buffer, let samples = buffer.floatChannelData else { fatalError("missing frame") }
    precondition(buffer.format.channelCount == 3 && expected.count == 3)
    precondition(buffer.frameLength == AVAudioFrameCount(expected[0].count))
    for channel in 0..<3 {
        for (i, value) in expected[channel].enumerated() {
            precondition(abs(samples[channel][i] - value) < 1e-6)
        }
    }
}

private func fixtureWrite(_ frame: AVAudioPCMBuffer, to path: String) throws {
    let format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: frame.format.sampleRate,
                               interleaved: true, channelLayout: frame.format.channelLayout!)
    let converter = AVAudioConverter(from: frame.format, to: format)!
    let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frame.frameLength)!
    try converter.convert(to: output, from: frame)
    let fd = open(path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
    precondition(fd >= 0)
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    let rate = UInt32(format.sampleRate)
    let writer = try SplitRecording(output: file, rate: rate, mic: 0)
    try file.write(contentsOf: wavHeader(rate: rate, frames: 0))
    try writer.append(output.int16ChannelData![0], frames: Int(output.frameLength))
    try writer.finish()
}

private func runInputLayoutFixture(_ name: String, output: String) throws {
    switch name {
    case "stereo-mic", "stereo-tap-first":
        // 스테레오 정수 마이크 + 두 평면에 들어온 스테레오 탭. 각 채널에 구별되는 값을 쓴다.
        let physical = TapStream(id: 10, asbd: fixturePCM(2, bits: 16, float: false))
        let mic = TapStream(id: 20, asbd: physical.asbd)
        let tap = TapStream(id: 21, asbd: fixturePCM(2, planar: true))
        let streams = name == "stereo-mic" ? [mic, tap] : [tap, mic]
        let first = try microphoneFirst(streams: streams, microphone: [physical], tapChannels: 2, beforeTap: [mic])
        precondition(first == (name == "stereo-mic"))
        let layout = try TapInputLayout(micChannels: 2, tapChannels: 2,
            streams: streams.map(\.asbd), micFirst: first)
        let micBuffer = [(2, fixtureBytes([Int16(16384), 8192, -8192, -16384]))]
        let tapBuffers = [
            (1, fixtureBytes([Float(-0.25), 0.375])),
            (1, fixtureBytes([Float(0.5), -0.875])),
        ]
        let frame = try fixtureFrame(layout, first ? micBuffer + tapBuffers : tapBuffers + micBuffer)
        fixtureCheck(frame, [[0.375, -0.375], [-0.25, 0.375], [0.5, -0.875]])
        try fixtureWrite(frame!, to: output)
    case "mono-mic-last":
        let mic = TapStream(id: 20, asbd: fixturePCM(1))
        let tap = TapStream(id: 21, asbd: fixturePCM(2))
        let first = try microphoneFirst(streams: [tap, mic], microphone: [mic], tapChannels: 2, beforeTap: [])
        precondition(!first)
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [tap.asbd, mic.asbd], micFirst: first)
        let frame = try fixtureFrame(layout, [(3, fixtureBytes([Float(-0.125), 0.5, 0.75]))])
        fixtureCheck(frame, [[0.75], [-0.125], [0.5]])
    case "float-four":
        // HAL은 같은 PCM인 연속 스트림을 한 interleaved 버퍼로 전달할 수도 있다.
        let layout = try TapInputLayout(micChannels: 2, tapChannels: 2,
            streams: [fixturePCM(2), fixturePCM(2)])
        let samples: [Float] = [0.125, 0.375, -0.25, 0.5, -0.125, -0.375, 0.25, -0.5]
        let frame = try fixtureFrame(layout, [(4, fixtureBytes(samples))])
        fixtureCheck(frame, [[0.25, -0.25], [-0.25, 0.25], [0.5, -0.5]])
        try fixtureWrite(frame!, to: output)
    case "settles", "never-ready":
        var polls = 0
        var pauses = 0
        do {
            _ = try settledTapInputLayout(attempts: 4, pause: { pauses += 1 }) {
                polls += 1
                if polls == 3 && name == "settles" {
                    return try TapInputLayout(micChannels: 1, tapChannels: 2,
                                              streams: [fixturePCM(1), fixturePCM(2)])
                }
                if polls == 4 {
                    return try TapInputLayout(micChannels: 1, tapChannels: 2,
                        streams: [fixturePCM(1), fixturePCM(2, rate: 44100)])
                }
                return try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [])
            }
            precondition(name == "settles" && polls == 3 && pauses == 2)
        } catch {
            precondition(name == "never-ready" && polls == 4 && pauses == 3)
            throw error
        }
    case "deadline":
        var polls = 0
        do {
            _ = try settledTapInputLayout(attempts: 41, pause: { fatalError("expired deadline") }, deadline: 0) {
                polls += 1
                return try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [])
            }
        } catch {
            precondition(polls == 1)
            throw error
        }
    case "microphone-selection":
        let builtin = TapMicrophone(id: 1, uid: "internal", transport: kAudioDeviceTransportTypeBuiltIn, channels: 2)
        let usb = TapMicrophone(id: 2, uid: "usb", transport: kAudioDeviceTransportTypeUSB, channels: 2)
        let virtual = TapMicrophone(id: 3, uid: "virtual", transport: kAudioDeviceTransportTypeVirtual, channels: 2)
        let speaker = TapMicrophone(id: 4, uid: "speaker", transport: kAudioDeviceTransportTypeBuiltIn, channels: 0)
        let interface = TapMicrophone(id: 5, uid: "interface", transport: kAudioDeviceTransportTypeUSB, channels: 8)
        precondition(tapMicrophone([speaker, virtual, usb, builtin], preferred: usb.id)?.id == builtin.id)
        precondition(tapMicrophone([speaker, virtual, usb], preferred: usb.id)?.id == usb.id)
        precondition(tapMicrophone([speaker, virtual, usb], preferred: virtual.id) == nil)
        precondition(tapMicrophone([speaker, interface], preferred: interface.id) == nil)
    case "s16", "s24", "s24-low", "s24-high", "s32", "f32", "f64":
        let bits: UInt32
        let data: Data
        switch name {
        case "s16":
            bits = 16; data = fixtureBytes([Int16(8192), -16384])
        case "s24":
            bits = 24; data = Data([0, 0, 0x20, 0, 0, 0xc0])
        case "s24-low":
            bits = 24; data = fixtureBytes([UInt32(0x00200000), 0x00c00000])
        case "s24-high":
            bits = 24; data = fixtureBytes([UInt32(0x20000000), 0xc0000000])
        case "s32":
            bits = 32; data = fixtureBytes([Int32(536870912), -1073741824])
        case "f32":
            bits = 32; data = fixtureBytes([Float(0.25), -0.5])
        default:
            bits = 64; data = fixtureBytes([Double(0.25), -0.5])
        }
        var micFormat = fixturePCM(1, bits: bits, float: name.hasPrefix("f"))
        if name == "s24-low" || name == "s24-high" {
            micFormat.mFormatFlags &= ~kAudioFormatFlagIsPacked
            if name == "s24-high" { micFormat.mFormatFlags |= kAudioFormatFlagIsAlignedHigh }
            micFormat.mBytesPerFrame = 4
            micFormat.mBytesPerPacket = 4
        }
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 1, streams: [micFormat, fixturePCM(1)])
        let frame = try fixtureFrame(layout, [(1, data), (1, fixtureBytes([Float(-0.75), 0.125]))])
        fixtureCheck(frame, [[0.25, -0.5], [-0.75, 0.125], [-0.75, 0.125]])
    case "silence":
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [fixturePCM(3)])
        let empty = try fixtureFrame(layout, [(3, Data())])
        precondition(empty == nil)
        let silent = try fixtureFrame(layout, [(3, fixtureBytes(Array(repeating: Float(0), count: 6)))])
        fixtureCheck(silent, [[0, 0], [0, 0], [0, 0]])
    case "warmup", "warmup-timeout", "missing-after-start", "empty-timeout":
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [fixturePCM(1), fixturePCM(2)])
        let reader = TapFrameReader(layout: layout)
        let partial = [(1, Data()), (2, fixtureBytes([Float(-0.125), 0.5]))]
        let full = [(1, fixtureBytes([Float(0.75)])), partial[1]]
        let wait = try withFixtureBuffers(partial) { try reader.next($0, now: 100) }
        precondition(wait == nil)
        if name == "warmup-timeout" {
            _ = try withFixtureBuffers(partial) { try reader.next($0, now: 100.51) }
        } else {
            let frame = try withFixtureBuffers(full) { try reader.next($0, now: 100.4) }
            fixtureCheck(frame, [[0.75], [-0.125], [0.5]])
            if name == "missing-after-start" {
                _ = try withFixtureBuffers(partial) { try reader.next($0, now: 100.41) }
            } else if name == "empty-timeout" {
                let empty = [(1, Data()), (2, Data())]
                let firstEmpty = try withFixtureBuffers(empty) { try reader.next($0, now: 102) }
                precondition(firstEmpty == nil)
                _ = try withFixtureBuffers(empty) { try reader.next($0, now: 102.51) }
            }
        }
    case "unidentified-streams":
        let first = TapStream(id: 20, asbd: fixturePCM(2))
        let last = TapStream(id: 21, asbd: fixturePCM(2))
        let physical = TapStream(id: 10, asbd: fixturePCM(2))
        let old = TapStream(id: 19, asbd: fixturePCM(2))
        _ = try microphoneFirst(streams: [first, last], microphone: [physical], tapChannels: 2, beforeTap: [old])
    case "wrong-channel-count":
        _ = try TapInputLayout(micChannels: 2, tapChannels: 2, streams: [fixturePCM(3)])
    case "conflicting-rates":
        _ = try TapInputLayout(micChannels: 1, tapChannels: 2,
            streams: [fixturePCM(1), fixturePCM(2, rate: 44100)])
    case "compressed":
        var compressed = fixturePCM(1)
        compressed.mFormatID = kAudioFormatMPEG4AAC
        _ = try TapInputLayout(micChannels: 1, tapChannels: 2, streams: [compressed, fixturePCM(2)])
    case "mixed-format-interleaved":
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2,
            streams: [fixturePCM(1, bits: 16, float: false), fixturePCM(2)])
        _ = try fixtureFrame(layout, [(3, Data(repeating: 0, count: 12))])
    case "partly-empty":
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2,
            streams: [fixturePCM(1), fixturePCM(2)])
        _ = try fixtureFrame(layout, [(1, Data()), (2, fixtureBytes([Float(0.25), 0.5]))])
    case "mismatched-frame-count":
        let layout = try TapInputLayout(micChannels: 1, tapChannels: 2,
            streams: [fixturePCM(1), fixturePCM(2)])
        _ = try fixtureFrame(layout, [(1, fixtureBytes([Float(0.5), 0.5])),
                                      (2, fixtureBytes([Float(0.25), 0.25]))])
    default:
        fatalError("unknown input layout fixture")
    }
}
