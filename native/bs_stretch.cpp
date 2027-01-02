// Libreria nativa di Banana Split per tonalità e velocità, basata su
// Signalsmith Stretch (MIT, nostra copia migliorata: vedi third_party/README.md).
// Un'unica funzione C, chiamata via ctypes.
#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <exception>
#include <utility>
#include <vector>

#include "bs_preecho.h"
#include "signalsmith-stretch.h"

#if defined(_WIN32)
#define BS_EXPORT extern "C" __declspec(dllexport)
#else
#define BS_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {

enum Profile { kMix = 0, kVocals = 1, kDrums = 2, kTonal = 3 };

using Planar = std::vector<std::vector<float>>;

// f0 mediano (Hz) dei tratti intonati, per scegliere la finestra della voce. 0 = non trovato.
// Autocorrelazione normalizzata (via FFT) su finestre di ~46 ms, una ogni ~0,19 s.
double medianF0(const Planar &in, int64_t frames, double samplerate) {
	int N = 1024;
	while (N < samplerate*0.046) N *= 2;
	int fft = 2*N;
	int tauMin = std::max(2, int(samplerate/1000)), tauMax = std::min(N - 2, int(samplerate/60));
	signalsmith::linear::SplitFFT<float> transform(fft);
	std::vector<std::complex<float>> time(fft), freq(fft);
	std::vector<double> f0s;
	std::vector<float> window(N);
	for (int i = 0; i < N; ++i) window[i] = float(0.5 - 0.5*std::cos(2*M_PI*(i + 0.5)/N));
	std::vector<double> winAcf(tauMax + 2, 0.0);
	for (int t = 0; t <= tauMax + 1; ++t)
		for (int i = 0; i + t < N; ++i) winAcf[t] += double(window[i])*window[i + t];
	double maxRms = 0;
	std::vector<std::pair<int64_t, double>> starts;
	for (int64_t s = 0; s + N <= frames; s += 4*N) {
		double e = 0;
		for (auto &ch : in)
			for (int i = 0; i < N; ++i) e += double(ch[size_t(s + i)])*ch[size_t(s + i)];
		starts.push_back({s, e});
		maxRms = std::max(maxRms, e);
	}
	std::vector<double> r(tauMax + 2);
	for (auto &se : starts) {
		if (se.second < maxRms*1e-3) continue; // pause e code: niente
		for (int i = 0; i < fft; ++i) {
			float v = 0;
			if (i < N)
				for (auto &ch : in) v += ch[size_t(se.first + i)];
			time[i] = {i < N ? v*window[i] : 0.0f, 0.0f};
		}
		transform.fft(time.data(), freq.data());
		for (auto &f : freq) f = std::norm(f);
		transform.ifft(freq.data(), time.data());
		double acf0 = time[0].real();
		if (!(acf0 > 0)) continue;
		double best = 0;
		for (int t = tauMin - 1; t <= tauMax + 1; ++t) {
			r[t] = time[t].real()/acf0/(winAcf[t]/winAcf[0]);
			if (t >= tauMin && t <= tauMax) best = std::max(best, r[t]);
		}
		if (best < 0.6) continue;
		for (int t = tauMin; t <= tauMax; ++t) {
			if (r[t] >= best*0.9 && r[t] >= r[t - 1] && r[t] >= r[t + 1]) {
				f0s.push_back(samplerate/t);
				break;
			}
		}
	}
	if (f0s.size() < 8) return 0;
	std::nth_element(f0s.begin(), f0s.begin() + f0s.size()/2, f0s.end());
	return f0s[f0s.size()/2];
}

// Finestra (secondi) per profilo. Voce: più corta per tessiture alte (meno sbavature su
// consonanti e formanti più stabili), lunga per voci gravi (serve risoluzione in frequenza).
// Batteria: mai trasposta, conta solo la risoluzione nel tempo.
double blockSeconds(int profile, double vocalF0) {
	if (profile == kDrums) return 0.04;
	if (profile == kVocals) {
		if (vocalF0 < 140) return 0.12; // anche 0 = non trovato
		if (vocalF0 < 200) return 0.10;
		if (vocalF0 < 280) return 0.08;
		return 0.07;
	}
	return 0.12;
}

void configure(signalsmith::stretch::SignalsmithStretch<float> &stretch, int channels,
               double samplerate, int profile, double vocalF0) {
	double block = blockSeconds(profile, vocalF0);
	stretch.configure(channels, int(samplerate*block), int(samplerate*block/4));
}

// Elabora `in` (planare, `frames` campioni) in `out` (planare, `outFrames`),
// con latenza compensata dalla libreria (exact = seek + process + flush).
bool run(Planar &in, int64_t frames, Planar &out, int64_t outFrames,
         double samplerate, double semitones, int profile, double vocalF0) {
	int channels = int(in.size());
	signalsmith::stretch::SignalsmithStretch<float> stretch(12345);
	configure(stretch, channels, samplerate, profile, vocalF0);
	if (profile == kDrums) semitones = 0; // la batteria non si trasporta
	stretch.setTransposeSemitones(float(semitones));
	if (profile == kVocals) {
		stretch.setFormantSemitones(0, true); // formanti conservati
		stretch.setFormantTrueEnvelope(true, float(60/samplerate), float(1000/samplerate),
		                               float(350/samplerate));
	}

	std::vector<float *> inPtr(channels), outPtr(channels);
	for (int c = 0; c < channels; ++c) {
		inPtr[c] = in[c].data();
		outPtr[c] = out[c].data();
	}
	if (!stretch.exact(inPtr, int(frames), outPtr, int(outFrames))) return false;
	// un campione non finito spalmerebbe NaN su un'intera finestra del limitatore
	for (auto &ch : out)
		for (auto &v : ch)
			if (!std::isfinite(v)) v = 0.0f;

	// Cambi di velocità: togli il pre-eco sopra i 200 Hz. Sulla voce trasposta no: la
	// correzione dei formanti cambia già l'energia per banda e il confronto non sarebbe equo.
	if (frames != outFrames && !(profile == kVocals && semitones != 0)) {
		bs::PreEchoLimiter limiter;
		limiter.freqRatio = std::pow(2.0, semitones/12);
		limiter.process(in, frames, out, outFrames, samplerate);
	}
	return true;
}

} // namespace

// Ritorna 0 se ok. `in`/`out` sono interleaved.
BS_EXPORT int bs_process(const float *in, int channels, int64_t frames, double samplerate,
                         double semitones, double tempo, int profile, float *out,
                         int64_t out_frames) {
	if (!in || !out || channels < 1 || frames < 1 || out_frames < 1 || samplerate <= 0 ||
	    !(tempo > 0) || profile < 0 || profile > 3 || frames > 2000000000 ||
	    out_frames > 2000000000)
		return 1;
	try {
		Planar planar(channels, std::vector<float>(size_t(frames)));
		for (int64_t i = 0; i < frames; ++i)
			for (int c = 0; c < channels; ++c) {
				float v = in[i * channels + c];
				planar[c][size_t(i)] = std::isfinite(v) ? v : 0.0f; // NaN/inf in ingresso: silenzio
			}

		// Il motore richiede un minimo di ingresso (latenza di ingresso + uscita).
		// Brani più corti: si accoda silenzio e si ritaglia l'uscita.
		double vocalF0 = profile == kVocals ? medianF0(planar, frames, samplerate) : 0;
		signalsmith::stretch::SignalsmithStretch<float> probe;
		configure(probe, channels, samplerate, profile, vocalF0);
		double rate = double(frames) / double(out_frames);
		int64_t minIn = int64_t(std::ceil(probe.outputSeekLength(float(rate)))) + 2;

		int64_t useIn = frames, useOut = out_frames;
		if (frames < minIn) {
			useIn = minIn;
			useOut = std::max<int64_t>(out_frames, int64_t(std::ceil(double(minIn) / rate)));
			for (auto &ch : planar) ch.resize(size_t(useIn), 0.0f);
		}

		Planar res(channels, std::vector<float>(size_t(useOut), 0.0f));
		if (!run(planar, useIn, res, useOut, samplerate, semitones, profile, vocalF0)) return 2;

		for (int64_t i = 0; i < out_frames; ++i)
			for (int c = 0; c < channels; ++c) {
				float v = res[c][size_t(i)];
				out[i * channels + c] = std::isfinite(v) ? v : 0.0f;
			}
		return 0;
	} catch (const std::exception &) {
		return 3;
	}
}
