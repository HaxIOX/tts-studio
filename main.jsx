<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>极简文字转语音工具</title>
    
    <!-- React & ReactDOM -->
    <script crossorigin src="https://unpkg.com/react@18/umd/react.production.min.js"></script>
    <script crossorigin src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></script>
    
    <!-- Babel for JSX -->
    <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>
    
    <!-- Tailwind CSS -->
    <script src="https://cdn.tailwindcss.com"></script>
    
    <!-- LameJS for MP3 Encoding -->
    <script src="https://cdn.jsdelivr.net/npm/lamejs@1.2.1/lame.min.js"></script>
    
    <!-- Lucide Icons -->
    <script src="https://unpkg.com/lucide@latest"></script>

    <style>
        @import url('https://gs.jurieo.com/gemini/fonts-googleapis/css2?family=Noto+Sans+SC:wght@300;400;500;700&display=swap');
        
        body {
            font-family: 'Noto Sans SC', sans-serif;
            background-color: #f3f4f6;
        }

        /* Custom Scrollbar */
        textarea::-webkit-scrollbar {
            width: 8px;
        }
        textarea::-webkit-scrollbar-track {
            background: #f1f1f1; 
        }
        textarea::-webkit-scrollbar-thumb {
            background: #cbd5e1; 
            border-radius: 4px;
        }
        textarea::-webkit-scrollbar-thumb:hover {
            background: #94a3b8; 
        }

        .range-slider::-webkit-slider-thumb {
            -webkit-appearance: none;
            appearance: none;
            width: 16px;
            height: 16px;
            background: #3b82f6;
            cursor: pointer;
            border-radius: 50%;
            margin-top: -6px;
        }
        .range-slider::-webkit-slider-runnable-track {
            width: 100%;
            height: 4px;
            cursor: pointer;
            background: #e2e8f0;
            border-radius: 2px;
        }

        .glass-panel {
            background: rgba(255, 255, 255, 0.95);
            backdrop-filter: blur(10px);
            border: 1px solid rgba(255, 255, 255, 0.2);
        }
    </style>
</head>
<body>
    <div id="root"></div>

    <script type="text/babel">
        const { useState, useEffect, useRef } = React;

        // --- Audio Processing Utilities ---

        // Resample AudioBuffer to target Sample Rate
        const resampleAudioBuffer = async (audioBuffer, targetSampleRate) => {
            const numberOfChannels = audioBuffer.numberOfChannels;
            const offlineContext = new OfflineAudioContext(
                numberOfChannels,
                audioBuffer.duration * targetSampleRate,
                targetSampleRate
            );

            const bufferSource = offlineContext.createBufferSource();
            bufferSource.buffer = audioBuffer;
            bufferSource.connect(offlineContext.destination);
            bufferSource.start(0);

            return await offlineContext.startRendering();
        };

        // Convert AudioBuffer to WAV Blob
        const bufferToWav = (buffer) => {
            const numOfChan = buffer.numberOfChannels;
            const length = buffer.length * numOfChan * 2 + 44;
            const bufferArray = new ArrayBuffer(length);
            const view = new DataView(bufferArray);
            const channels = [];
            let i;
            let sample;
            let offset = 0;
            let pos = 0;

            // write RIFF chunk descriptor
            writeString(view, pos, 'RIFF'); pos += 4;
            view.setUint32(pos, length - 8, true); pos += 4;
            writeString(view, pos, 'WAVE'); pos += 4;

            // write fmt sub-chunk
            writeString(view, pos, 'fmt '); pos += 4;
            view.setUint32(pos, 16, true); pos += 4;
            view.setUint16(pos, 1, true); pos += 2;
            view.setUint16(pos, numOfChan, true); pos += 2;
            view.setUint32(pos, buffer.sampleRate, true); pos += 4;
            view.setUint32(pos, buffer.sampleRate * 2 * numOfChan, true); pos += 4;
            view.setUint16(pos, numOfChan * 2, true); pos += 2;
            view.setUint16(pos, 16, true); pos += 2;

            // write data sub-chunk
            writeString(view, pos, 'data'); pos += 4;
            view.setUint32(pos, length - pos - 4, true); pos += 4;

            // write interleaved data
            for(i = 0; i < buffer.numberOfChannels; i++)
                channels.push(buffer.getChannelData(i));

            while(pos < length) {
                for(i = 0; i < numOfChan; i++) {
                    sample = Math.max(-1, Math.min(1, channels[i][offset]));
                    sample = (0.5 + sample < 0 ? sample * 32768 : sample * 32767)|0;
                    view.setInt16(pos, sample, true); 
                    pos += 2;
                }
                offset++;
            }

            return new Blob([view], { type: 'audio/wav' });
        };

        const writeString = (view, offset, string) => {
            for (let i = 0; i < string.length; i++) {
                view.setUint8(offset + i, string.charCodeAt(i));
            }
        };

        // Convert AudioBuffer to MP3 Blob using lamejs
        const bufferToMp3 = (buffer) => {
            const channels = buffer.numberOfChannels;
            const sampleRate = buffer.sampleRate;
            const samples = buffer.getChannelData(0); // Use mono or stereo
            
            // lamejs requires Int16 samples
            const mp3encoder = new lamejs.Mp3Encoder(channels, sampleRate, 128);
            const samplesInt16 = new Int16Array(samples.length);
            
            for (let i = 0; i < samples.length; i++) {
                samplesInt16[i] = samples[i] < 0 ? samples[i] * 0x8000 : samples[i] * 0x7FFF;
            }

            const mp3Data = [];
            // Encode in chunks
            const sampleBlockSize = 1152; 
            for (let i = 0; i < samplesInt16.length; i += sampleBlockSize) {
                const sampleChunk = samplesInt16.subarray(i, i + sampleBlockSize);
                const mp3buf = mp3encoder.encodeBuffer(sampleChunk);
                if (mp3buf.length > 0) {
                    mp3Data.push(mp3buf);
                }
            }
            
            const endBuf = mp3encoder.flush();
            if (endBuf.length > 0) {
                mp3Data.push(endBuf);
            }

            return new Blob(mp3Data, { type: 'audio/mp3' });
        };
        
        // Convert AudioBuffer to Raw PCM Blob (no header)
        const bufferToPCM = (buffer) => {
             const numOfChan = buffer.numberOfChannels;
             const length = buffer.length * numOfChan * 2;
             const bufferArray = new ArrayBuffer(length);
             const view = new DataView(bufferArray);
             const channels = [];
             let i;
             let sample;
             let offset = 0;
             let pos = 0;

             for(i = 0; i < buffer.numberOfChannels; i++)
                channels.push(buffer.getChannelData(i));

             while(pos < length) {
                for(i = 0; i < numOfChan; i++) {
                    sample = Math.max(-1, Math.min(1, channels[i][offset]));
                    sample = (0.5 + sample < 0 ? sample * 32768 : sample * 32767)|0;
                    view.setInt16(pos, sample, true); 
                    pos += 2;
                }
                offset++;
             }
             return new Blob([view], { type: 'application/octet-stream' });
        }


        // --- Components ---

        const App = () => {
            const [text, setText] = useState('欢迎使用文字转语音工具。请输入您想要转换的文字，点击试听或导出音频。');
            const [voices, setVoices] = useState([]);
            const [selectedVoice, setSelectedVoice] = useState(null);
            const [rate, setRate] = useState(1);
            const [pitch, setPitch] = useState(1);
            const [format, setFormat] = useState('mp3'); // mp3, wav, pcm
            const [sampleRate, setSampleRate] = useState(44100); // 44100, 16000, 8000
            
            const [isSpeaking, setIsSpeaking] = useState(false);
            const [isProcessing, setIsProcessing] = useState(false);
            const [progress, setProgress] = useState('');
            
            const synth = window.speechSynthesis;

            // Load Voices
            useEffect(() => {
                const loadVoices = () => {
                    let vs = synth.getVoices();
                    // Prioritize Chinese voices if available, but show all
                    vs = vs.sort((a, b) => {
                        const aZh = a.lang.includes('zh') ? 1 : 0;
                        const bZh = b.lang.includes('zh') ? 1 : 0;
                        return bZh - aZh;
                    });
                    setVoices(vs);
                    if (vs.length > 0) setSelectedVoice(vs[0].name);
                };

                loadVoices();
                if (speechSynthesis.onvoiceschanged !== undefined) {
                    speechSynthesis.onvoiceschanged = loadVoices;
                }
                
                // Icon initialization
                lucide.createIcons();
            }, []);

            useEffect(() => {
                lucide.createIcons();
            }, [isSpeaking, isProcessing]);

            // Preview Function
            const handleSpeak = () => {
                if (synth.speaking) {
                    synth.cancel();
                    setIsSpeaking(false);
                    return;
                }

                if (text !== '') {
                    const utterThis = new SpeechSynthesisUtterance(text);
                    const voice = voices.find(v => v.name === selectedVoice);
                    if (voice) utterThis.voice = voice;
                    utterThis.pitch = pitch;
                    utterThis.rate = rate;
                    
                    utterThis.onstart = () => setIsSpeaking(true);
                    utterThis.onend = () => setIsSpeaking(false);
                    utterThis.onerror = () => setIsSpeaking(false);

                    synth.speak(utterThis);
                }
            };

            // Export Function (The Core Logic)
            const handleExport = async () => {
                if (!text) return;

                // Stop any current playback
                synth.cancel();
                setIsSpeaking(false);
                
                if (!window.MediaRecorder) {
                    alert('您的浏览器不支持 MediaRecorder，无法导出音频。');
                    return;
                }

                try {
                    const confirmMsg = "【重要提示】\n\n由于浏览器安全限制，导出音频需要录制当前标签页的声音。\n\n1. 点击确定后，在弹出的窗口中选择【这个标签页 (This Tab)】。\n2. 务必勾选底部的【分享标签页音频 (Share tab audio)】。\n3. 点击分享后，音频将自动播放并录制。";
                    if(!confirm(confirmMsg)) return;

                    // 1. Capture System Audio (Tab Audio)
                    const stream = await navigator.mediaDevices.getDisplayMedia({
                        video: true, // Required to get tab audio in some browsers
                        audio: true,
                        preferCurrentTab: true, // Experimental
                        selfBrowserSurface: "include" // Experimental
                    });

                    // Check if user actually shared audio
                    const audioTrack = stream.getAudioTracks()[0];
                    if (!audioTrack) {
                        alert("未检测到音频轨道。请确保在分享时勾选了'分享音频'。");
                        stream.getTracks().forEach(track => track.stop());
                        return;
                    }

                    setIsProcessing(true);
                    setProgress('正在录制...');

                    // 2. Setup MediaRecorder
                    const chunks = [];
                    const mediaRecorder = new MediaRecorder(stream);
                    
                    mediaRecorder.ondataavailable = (e) => chunks.push(e.data);
                    
                    mediaRecorder.onstop = async () => {
                        // Stop all tracks (removes the "sharing" banner)
                        stream.getTracks().forEach(track => track.stop());
                        
                        setProgress('正在转码...');
                        
                        const blob = new Blob(chunks, { type: 'audio/webm; codecs=opus' });
                        const arrayBuffer = await blob.arrayBuffer();
                        const audioContext = new (window.AudioContext || window.webkitAudioContext)();
                        const audioBuffer = await audioContext.decodeAudioData(arrayBuffer);

                        // 3. Resample
                        let processedBuffer = audioBuffer;
                        if (audioBuffer.sampleRate !== parseInt(sampleRate)) {
                            processedBuffer = await resampleAudioBuffer(audioBuffer, parseInt(sampleRate));
                        }

                        // 4. Convert Format
                        let resultBlob;
                        let extension;
                        
                        if (format === 'mp3') {
                            resultBlob = bufferToMp3(processedBuffer);
                            extension = 'mp3';
                        } else if (format === 'wav') {
                            resultBlob = bufferToWav(processedBuffer);
                            extension = 'wav';
                        } else {
                            resultBlob = bufferToPCM(processedBuffer);
                            extension = 'pcm';
                        }

                        // 5. Download
                        const url = URL.createObjectURL(resultBlob);
                        const a = document.createElement('a');
                        a.style.display = 'none';
                        a.href = url;
                        a.download = `audio_export_${Date.now()}.${extension}`;
                        document.body.appendChild(a);
                        a.click();
                        
                        setTimeout(() => {
                            document.body.removeChild(a);
                            window.URL.revokeObjectURL(url);
                            setIsProcessing(false);
                            setProgress('');
                        }, 100);
                    };

                    // 3. Start Recording & Speaking
                    mediaRecorder.start();
                    
                    const utterThis = new SpeechSynthesisUtterance(text);
                    const voice = voices.find(v => v.name === selectedVoice);
                    if (voice) utterThis.voice = voice;
                    utterThis.pitch = pitch;
                    utterThis.rate = rate;

                    // Small delay to ensure recorder is ready
                    setTimeout(() => {
                        utterThis.onend = () => {
                            // Stop recording slightly after speech ends to catch reverb/tail
                            setTimeout(() => {
                                mediaRecorder.stop();
                            }, 500);
                        };
                        synth.speak(utterThis);
                    }, 500);

                } catch (err) {
                    console.error(err);
                    setIsProcessing(false);
                    // alert('导出被取消或发生错误: ' + err.message);
                }
            };

            return (
                <div className="min-h-screen flex items-center justify-center p-4">
                    <div className="glass-panel w-full max-w-4xl rounded-2xl shadow-2xl overflow-hidden flex flex-col md:flex-row">
                        
                        {/* Left Side: Controls */}
                        <div className="w-full md:w-1/3 bg-white bg-opacity-60 p-6 border-r border-gray-100 flex flex-col gap-6">
                            <div className="flex items-center gap-2 mb-2">
                                <div className="bg-blue-600 p-2 rounded-lg text-white">
                                    <i data-lucide="mic-vocal" className="w-6 h-6"></i>
                                </div>
                                <h1 className="text-xl font-bold text-gray-800">语音合成助手</h1>
                            </div>

                            {/* Voice Selection */}
                            <div className="space-y-2">
                                <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider">选择语音 (Voice)</label>
                                <div className="relative">
                                    <select 
                                        className="w-full p-3 bg-white border border-gray-200 rounded-xl appearance-none focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm shadow-sm"
                                        value={selectedVoice || ''}
                                        onChange={(e) => setSelectedVoice(e.target.value)}
                                    >
                                        {voices.map((voice, idx) => (
                                            <option key={idx} value={voice.name}>
                                                {voice.name} ({voice.lang})
                                            </option>
                                        ))}
                                    </select>
                                    <div className="absolute right-3 top-3.5 text-gray-400 pointer-events-none">
                                        <i data-lucide="chevron-down" className="w-4 h-4"></i>
                                    </div>
                                </div>
                            </div>

                            {/* Sliders */}
                            <div className="space-y-4">
                                <div>
                                    <div className="flex justify-between mb-1">
                                        <label className="text-xs font-semibold text-gray-500 uppercase">语速 (Rate)</label>
                                        <span className="text-xs font-medium text-blue-600">{rate}x</span>
                                    </div>
                                    <input 
                                        type="range" min="0.5" max="2" step="0.1" 
                                        value={rate}
                                        onChange={(e) => setRate(parseFloat(e.target.value))}
                                        className="range-slider w-full h-2 bg-gray-200 rounded-lg appearance-none cursor-pointer"
                                    />
                                </div>
                                <div>
                                    <div className="flex justify-between mb-1">
                                        <label className="text-xs font-semibold text-gray-500 uppercase">音调 (Pitch)</label>
                                        <span className="text-xs font-medium text-blue-600">{pitch}</span>
                                    </div>
                                    <input 
                                        type="range" min="0.5" max="2" step="0.1" 
                                        value={pitch}
                                        onChange={(e) => setPitch(parseFloat(e.target.value))}
                                        className="range-slider w-full h-2 bg-gray-200 rounded-lg appearance-none cursor-pointer"
                                    />
                                </div>
                            </div>

                            <hr className="border-gray-200" />

                            {/* Export Settings */}
                            <div className="space-y-4">
                                <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider">导出设置</label>
                                
                                <div className="grid grid-cols-2 gap-3">
                                    <div>
                                        <label className="text-xs text-gray-400 block mb-1">格式</label>
                                        <select 
                                            value={format}
                                            onChange={(e) => setFormat(e.target.value)}
                                            className="w-full p-2 bg-white border border-gray-200 rounded-lg text-sm focus:ring-1 focus:ring-blue-500"
                                        >
                                            <option value="mp3">MP3</option>
                                            <option value="wav">WAV</option>
                                            <option value="pcm">PCM</option>
                                        </select>
                                    </div>
                                    <div>
                                        <label className="text-xs text-gray-400 block mb-1">频率 (Hz)</label>
                                        <select 
                                            value={sampleRate}
                                            onChange={(e) => setSampleRate(e.target.value)}
                                            className="w-full p-2 bg-white border border-gray-200 rounded-lg text-sm focus:ring-1 focus:ring-blue-500"
                                        >
                                            <option value="48000">48k (DVD)</option>
                                            <option value="44100">44.1k (CD)</option>
                                            <option value="32000">32k (Mid Hi-Fi)</option>
                                            <option value="22050">22k (Radio)</option>
                                            <option value="16000">16k (VoIP)</option>
                                            <option value="12000">12k (Low BW)</option>
                                            <option value="8000">8k (Phone)</option>
                                        </select>
                                    </div>
                                </div>
                            </div>

                        </div>

                        {/* Right Side: Input & Actions */}
                        <div className="w-full md:w-2/3 p-6 flex flex-col bg-white">
                            <label className="text-xs font-semibold text-gray-500 uppercase tracking-wider mb-2">输入文本 (Text)</label>
                            <textarea 
                                className="flex-1 w-full p-4 bg-gray-50 border border-gray-200 rounded-xl resize-none focus:outline-none focus:ring-2 focus:ring-blue-500 focus:bg-white transition-all text-gray-700 leading-relaxed text-lg placeholder-gray-300"
                                placeholder="在此输入文字..."
                                value={text}
                                onChange={(e) => setText(e.target.value)}
                            ></textarea>

                            {/* Action Bar */}
                            <div className="mt-6 flex flex-col sm:flex-row items-center gap-4 justify-between">
                                <div className="text-sm text-gray-400">
                                    {text.length} 字符
                                </div>
                                
                                <div className="flex gap-3 w-full sm:w-auto">
                                    <button 
                                        onClick={handleSpeak}
                                        disabled={isProcessing}
                                        className={`flex-1 sm:flex-none flex items-center justify-center gap-2 px-6 py-3 rounded-xl font-medium transition-all ${
                                            isSpeaking 
                                            ? 'bg-red-50 text-red-600 hover:bg-red-100 border border-red-200' 
                                            : 'bg-gray-100 text-gray-700 hover:bg-gray-200'
                                        }`}
                                    >
                                        {isSpeaking ? (
                                            <>
                                                <i data-lucide="square" className="w-4 h-4 fill-current"></i>
                                                停止
                                            </>
                                        ) : (
                                            <>
                                                <i data-lucide="play" className="w-4 h-4 fill-current"></i>
                                                试听
                                            </>
                                        )}
                                    </button>

                                    <button 
                                        onClick={handleExport}
                                        disabled={isSpeaking || isProcessing || !text}
                                        className="flex-1 sm:flex-none flex items-center justify-center gap-2 px-6 py-3 bg-blue-600 hover:bg-blue-700 text-white rounded-xl font-medium shadow-lg shadow-blue-200 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                                    >
                                        {isProcessing ? (
                                            <>
                                                <i data-lucide="loader-2" className="w-4 h-4 animate-spin"></i>
                                                {progress}
                                            </>
                                        ) : (
                                            <>
                                                <i data-lucide="download" className="w-4 h-4"></i>
                                                导出音频
                                            </>
                                        )}
                                    </button>
                                </div>
                            </div>
                            
                            <div className="mt-4 p-3 bg-blue-50 rounded-lg border border-blue-100 flex gap-3 text-xs text-blue-800">
                                <i data-lucide="info" className="w-4 h-4 flex-shrink-0 mt-0.5"></i>
                                <div>
                                    <span className="font-bold">导出提示：</span> 点击导出时，浏览器会弹出“选择共享屏幕”窗口。请务必选择 <span className="font-bold underline">标签页 (Tab)</span> 并勾选 <span className="font-bold underline">分享音频</span>，否则无法录制声音。
                                </div>
                            </div>

                        </div>
                    </div>
                </div>
            );
        };

        const root = ReactDOM.createRoot(document.getElementById('root'));
        root.render(<App />);
    </script>
</body>
</html>
