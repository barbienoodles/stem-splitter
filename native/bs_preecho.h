// Banana Split: limitatore di pre-eco / sbavature temporali dopo lo stretch.
//
// Il vocoder di fase (blocchi lunghi) sparge ogni attacco su tutta la finestra di analisi:
// rallentando, parte dell'energia compare PRIMA del colpo (pre-eco) e il colpo perde
// nitidezza. Qui confrontiamo, per bande di frequenza e con finestre corte (~12 ms),
// l'energia dell'uscita con quella dell'ingresso riportata sulla scala temporale
// dell'uscita: dove l'uscita supera l'ingresso di oltre `headroomDb` (cioè energia che
// nell'originale in quel momento non c'era), la si riporta al livello dell'originale.
// Altrove il guadagno è 1 e il segnale passa identico (ricostruzione perfetta).
#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <vector>

#include "signalsmith-linear/fft.h"

namespace bs {

struct PreEchoLimiter {
	double headroomDb = 3;   // margine prima di intervenire
	double minHz = 200;      // bande trattate: [minHz, maxHz]; più in basso le finestre corte
	double maxHz = 1e9;      // non stimano bene l'energia
	double windowSec = 0.0116; // finestra di analisi (~12 ms)
	double floorDb = -40;    // attenuazione massima
	double freqRatio = 1;    // trasposizione (uscita/ingresso) per allineare le bande
	int contextFrames = 1;   // tolleranza temporale (in frame) sull'ingresso

	// in/out planari; out viene modificato sul posto. rate = inFrames/outFrames.
	void process(const std::vector<std::vector<float>> &in, int64_t inFrames,
	             std::vector<std::vector<float>> &out, int64_t outFrames, double samplerate) {
		int channels = int(out.size());
		if (channels < 1 || inFrames < 1 || outFrames < 1) return;
		int N = 256;
		while (N < samplerate*windowSec) N *= 2;
		int H = N/4;
		int bins = N/2 + 1;
		double rate = double(inFrames)/double(outFrames);

		using Complex = std::complex<float>;
		signalsmith::linear::SplitFFT<float> fft(N);
		std::vector<float> window(N);
		for (int i = 0; i < N; ++i) window[i] = float(0.5 - 0.5*std::cos(2*M_PI*(i + 0.5)/N));
		double wsum = 0;
		for (int i = 0; i < N; ++i) wsum += double(window[i])*window[i];
		float olaScale = float(H/wsum); // Hann^2 con passo N/4 -> somma costante

		// Bande (uscita): mezze ottave da minHz fino a Nyquist
		std::vector<double> edges;
		double top = std::min(samplerate*0.5, maxHz);
		for (double f = minHz; f < top*0.999; f *= std::pow(2.0, 1.0/2)) edges.push_back(f);
		edges.push_back(top);
		int nBands = int(edges.size()) - 1;
		if (nBands < 1) return;
		auto binOf = [&](double f) { return std::max(0, std::min(bins - 1, int(std::round(f*N/samplerate)))); };
		std::vector<int> outLo(nBands), outHi(nBands), inLo(nBands), inHi(nBands);
		for (int b = 0; b < nBands; ++b) {
			outLo[b] = binOf(edges[b]);
			outHi[b] = std::max(outLo[b] + 1, binOf(edges[b + 1]));
			inLo[b] = binOf(edges[b]/freqRatio);
			inHi[b] = std::max(inLo[b] + 1, binOf(edges[b + 1]/freqRatio));
		}

		std::vector<Complex> time(N), freq(N);
		auto frameSpectrum = [&](const std::vector<std::vector<float>> &x, int64_t len, int c, int64_t centre) {
			for (int i = 0; i < N; ++i) {
				int64_t idx = centre - N/2 + i;
				float v = (idx >= 0 && idx < len) ? x[c][size_t(idx)] : 0.0f;
				time[i] = Complex(v*window[i], 0);
			}
			fft.fft(time.data(), freq.data());
		};

		// Energia per banda dell'ingresso, frame centrati su k*H
		int64_t nIn = inFrames/H + 2;
		std::vector<float> inPow(size_t(nIn)*nBands, 0.0f);
		std::vector<float> binPow(bins);
		for (int64_t k = 0; k < nIn; ++k) {
			std::fill(binPow.begin(), binPow.end(), 0.0f);
			for (int c = 0; c < int(in.size()); ++c) {
				frameSpectrum(in, inFrames, c, k*H);
				for (int i = 0; i < bins; ++i) binPow[i] += std::norm(freq[i]);
			}
			for (int b = 0; b < nBands; ++b) {
				double s = 0;
				for (int i = inLo[b]; i < inHi[b]; ++i) s += binPow[i];
				// normalizza per larghezza, così bande mappate di larghezza diversa restano confrontabili
				inPow[size_t(k)*nBands + b] = float(s*(outHi[b] - outLo[b])/double(inHi[b] - inLo[b]));
			}
		}

		double headroom = std::pow(10.0, headroomDb/10);
		float gainFloor = float(std::pow(10.0, floorDb/20));
		std::vector<std::vector<float>> result(channels, std::vector<float>(size_t(outFrames), 0.0f));
		std::vector<std::vector<Complex>> spectra(channels, std::vector<Complex>(N));
		std::vector<float> gains(nBands), binGain(bins);
		std::vector<double> centres(nBands);
		for (int b = 0; b < nBands; ++b) centres[b] = 0.5*(outLo[b] + outHi[b]);
		int64_t jStart = -(N/H), jEnd = outFrames/H + N/H;
		bool anyChange = false;
		for (int64_t j = jStart; j <= jEnd; ++j) {
			int64_t centre = j*H;
			std::fill(binPow.begin(), binPow.end(), 0.0f);
			for (int c = 0; c < channels; ++c) {
				frameSpectrum(out, outFrames, c, centre);
				spectra[c] = freq;
				for (int i = 0; i < bins; ++i) binPow[i] += std::norm(freq[i]);
			}
			double pos = double(centre)*rate/H;
			int64_t k0 = int64_t(std::floor(pos)) - contextFrames, k1 = int64_t(std::ceil(pos)) + contextFrames;
			bool changed = false;
			for (int b = 0; b < nBands; ++b) {
				double allowed = 0;
				for (int64_t k = std::max<int64_t>(0, k0); k <= std::min<int64_t>(nIn - 1, k1); ++k) {
					allowed = std::max<double>(allowed, inPow[size_t(k)*nBands + b]);
				}
				double s = 0;
				for (int i = outLo[b]; i < outHi[b]; ++i) s += binPow[i];
				float g = 1;
				if (s > allowed*headroom && s > 1e-20) {
					g = float(std::sqrt(allowed*headroom/s));
					g = std::max(g, gainFloor);
					changed = true;
				}
				gains[b] = g;
			}
			// guadagno per bin: interpolazione lineare tra i centri di banda; sotto minHz nessun intervento
			if (changed) {
				anyChange = true;
				for (int i = 0; i < bins; ++i) {
					if (i < outLo[0] || i >= outHi[nBands - 1]) { binGain[i] = 1; continue; }
					if (i <= centres[0]) { binGain[i] = gains[0]; continue; }
					if (i >= centres[nBands - 1]) { binGain[i] = gains[nBands - 1]; continue; }
					int b = 0;
					while (b + 1 < nBands && centres[b + 1] < i) ++b;
					double r = (i - centres[b])/(centres[b + 1] - centres[b]);
					binGain[i] = float(gains[b] + (gains[b + 1] - gains[b])*r);
				}
			}
			for (int c = 0; c < channels; ++c) {
				auto &sp = spectra[c];
				if (changed) {
					for (int i = 0; i < bins; ++i) sp[i] *= binGain[i];
					for (int i = 1; i < N/2; ++i) sp[N - i] = std::conj(sp[i]);
				}
				fft.ifft(sp.data(), time.data());
				float scale = olaScale/N;
				for (int i = 0; i < N; ++i) {
					int64_t idx = centre - N/2 + i;
					if (idx >= 0 && idx < outFrames) result[c][size_t(idx)] += time[i].real()*window[i]*scale;
				}
			}
		}
		if (!anyChange) return;
		for (int c = 0; c < channels; ++c) out[c].swap(result[c]);
	}
};

} // namespace bs
