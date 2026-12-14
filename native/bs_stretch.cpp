// Libreria nativa di Banana Split per tonalità e velocità, basata su
// Signalsmith Stretch (MIT). Un'unica funzione C, chiamata via ctypes.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <exception>
#include <vector>

#include "signalsmith-stretch.h"

#if defined(_WIN32)
#define BS_EXPORT extern "C" __declspec(dllexport)
#else
#define BS_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {

enum Profile { kMix = 0, kVocals = 1, kDrums = 2, kTonal = 3 };

using Planar = std::vector<std::vector<float>>;

// Elabora `in` (planare, `frames` campioni) in `out` (planare, `outFrames`),
// con latenza compensata dalla libreria (exact = seek + process + flush).
bool run(Planar &in, int64_t frames, Planar &out, int64_t outFrames,
         double samplerate, double semitones, int profile) {
	int channels = int(in.size());
	signalsmith::stretch::SignalsmithStretch<float> stretch(12345);
	stretch.presetDefault(channels, float(samplerate));
	if (profile == kDrums) semitones = 0; // la batteria non si trasporta
	stretch.setTransposeSemitones(float(semitones));
	if (profile == kVocals) stretch.setFormantSemitones(0, true); // formanti conservati

	std::vector<float *> inPtr(channels), outPtr(channels);
	for (int c = 0; c < channels; ++c) {
		inPtr[c] = in[c].data();
		outPtr[c] = out[c].data();
	}
	return stretch.exact(inPtr, int(frames), outPtr, int(outFrames));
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
			for (int c = 0; c < channels; ++c) planar[c][size_t(i)] = in[i * channels + c];

		// Il motore richiede un minimo di ingresso (latenza di ingresso + uscita).
		// Brani più corti: si accoda silenzio e si ritaglia l'uscita.
		signalsmith::stretch::SignalsmithStretch<float> probe;
		probe.presetDefault(channels, float(samplerate));
		double rate = double(frames) / double(out_frames);
		int64_t minIn = int64_t(std::ceil(probe.outputSeekLength(float(rate)))) + 2;

		int64_t useIn = frames, useOut = out_frames;
		if (frames < minIn) {
			useIn = minIn;
			useOut = std::max<int64_t>(out_frames, int64_t(std::ceil(double(minIn) / rate)));
			for (auto &ch : planar) ch.resize(size_t(useIn), 0.0f);
		}

		Planar res(channels, std::vector<float>(size_t(useOut), 0.0f));
		if (!run(planar, useIn, res, useOut, samplerate, semitones, profile)) return 2;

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
