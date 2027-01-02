// Banana Split: limitatore di pre-eco / sbavature temporali dopo lo stretch.
//
// Il vocoder di fase (blocchi lunghi) sparge ogni attacco su tutta la finestra di analisi:
// rallentando, parte dell'energia compare PRIMA del colpo (pre-eco) e il colpo perde
// nitidezza. Qui confrontiamo, per bande di frequenza e con finestre corte (~12 ms),
// l'energia dell'uscita con quella dell'ingresso riportata sulla scala temporale
// dell'uscita: dove l'uscita supera l'ingresso di oltre `headroomDb` (cioè energia che
// nell'originale in quel momento non c'era), la si riporta al livello dell'originale.
// Altrove il segnale passa identico (i campioni non toccati da alcun intervento non vengono
// riscritti).
//
// Con la trasposizione, la banda [a, b] dell'uscita si confronta con [a/r, b/r] dell'ingresso:
// il motore conserva l'energia sia dei parziali sia del rumore in quella corrispondenza, quindi
// nessuna normalizzazione per larghezza. Le bande hanno pesi frazionari ai bordi e, sul lato
// ingresso, un margine pari al lobo principale della finestra: un parziale vicino al bordo
// (che dopo la trasposizione cade in una posizione relativa diversa) non viene mai contato
// meno in ingresso che in uscita, quindi il livello dei suoni stabili non cambia.
#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <vector>

#include "signalsmith-linear/fft.h"

namespace bs {

struct PreEchoLimiter {
	double headroomDb = 3;     // margine prima di intervenire
	double minHz = 200;        // sotto questa frequenza le finestre corte non stimano bene l'energia
	double maxHz = 1e9;        // bande trattate: [minHz, maxHz]
	double floorDb = -40;      // attenuazione massima
	double freqRatio = 1;      // trasposizione (uscita/ingresso) per allineare le bande
	double windowSec = 0.0116; // finestra di analisi (~12 ms)
	int contextFrames = 1;     // tolleranza temporale (in frame) sull'ingresso

	// in/out planari; out viene modificato sul posto. rate = inFrames/outFrames.
	void process(const std::vector<std::vector<float>> &in, int64_t inFrames,
	             std::vector<std::vector<float>> &out, int64_t outFrames, double samplerate) {
		int channels = int(out.size());
		if (channels < 1 || inFrames < 1 || outFrames < 1 || !(freqRatio > 0)) return;
		int N = 256;
		while (N < samplerate*windowSec) N *= 2;
		int H = N/4, overlap = N/H;
		int bins = N/2 + 1;
		double rate = double(inFrames)/double(outFrames);
		double binHz = samplerate/N;
		const double lobe = 2; // semi-larghezza del lobo principale di Hann, in bin

		using Complex = std::complex<float>;
		signalsmith::linear::SplitFFT<float> fft(N);
		std::vector<float> window(N);
		for (int i = 0; i < N; ++i) window[i] = float(0.5 - 0.5*std::cos(2*M_PI*(i + 0.5)/N));
		double wsum = 0;
		for (int i = 0; i < N; ++i) wsum += double(window[i])*window[i];
		float olaScale = float(H/wsum); // Hann^2 con passo N/4 -> somma costante

		// Bande dell'uscita (in bin frazionari): mezze ottave, larghe almeno 6 bin; la prima parte
		// un lobo sopra minHz, così l'energia sotto minHz non vi entra per dispersione.
		double top = std::min(samplerate*0.5, maxHz)/binHz;
		std::vector<double> edges;
		for (double e = minHz/binHz + lobe; e < top - 3; e = std::max(e*std::sqrt(2.0), e + 6)) edges.push_back(e);
		if (edges.size() < 1) return;
		edges.push_back(top);
		int nBands = int(edges.size()) - 1;
		// somma di potenza con peso frazionario: il bin i copre [i - 1/2, i + 1/2]
		auto bandSum = [&](const std::vector<float> &p, double lo, double hi) {
			lo = std::max(0.0, lo);
			hi = std::min(double(bins) - 0.5, hi);
			double s = 0;
			for (int i = std::max(0, int(std::floor(lo + 0.5))); i < bins && i - 0.5 < hi; ++i) {
				double w = std::min(hi, i + 0.5) - std::max(lo, i - 0.5);
				if (w > 0) s += w*p[i];
			}
			return s;
		};

		std::vector<Complex> time(N), freq(N);
		auto frameSpectrum = [&](const std::vector<std::vector<float>> &x, int64_t len, int c, int64_t centre) {
			for (int i = 0; i < N; ++i) {
				int64_t idx = centre - N/2 + i;
				float v = (idx >= 0 && idx < len) ? x[c][size_t(idx)] : 0.0f;
				time[i] = Complex(v*window[i], 0);
			}
			fft.fft(time.data(), freq.data());
		};

		// Energia per banda dell'ingresso (già riportata alle bande dell'uscita), frame centrati su k*H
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
				inPow[size_t(k)*nBands + b] = float(bandSum(binPow, edges[b]/freqRatio - lobe,
				                                              edges[b + 1]/freqRatio + lobe));
			}
		}

		double headroom = std::pow(10.0, headroomDb/10);
		float gainFloor = float(std::pow(10.0, floorDb/20));
		std::vector<std::vector<Complex>> spectra(channels, std::vector<Complex>(N));
		std::vector<float> gains(nBands), rawGains(nBands), binGain(bins);
		std::vector<double> centres(nBands);
		for (int b = 0; b < nBands; ++b) centres[b] = 0.5*(edges[b] + edges[b + 1]);
		// Accumulo di sintesi: solo N campioni per canale (la finestra corrente), scritti in `out`
		// appena completi. Non serve una seconda copia dell'uscita intera.
		std::vector<std::vector<float>> acc(channels, std::vector<float>(N, 0.0f));
		std::vector<char> changedRing(overlap, 0); // interventi negli ultimi `overlap` frame
		int64_t jStart = -overlap, jEnd = outFrames/H + overlap;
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
				double s = bandSum(binPow, edges[b], edges[b + 1]);
				float g = 1;
				if (s > allowed*headroom && s > 1e-20) g = std::max(float(std::sqrt(allowed*headroom/s)), gainFloor);
				rawGains[b] = g;
			}
			// Una banda si attenua solo se lo fa anche una vicina: le code (lobi laterali) di un
			// parziale forte, che la trasposizione allarga o stringe in modo diverso da ingresso a
			// uscita, non devono abbassare il parziale stesso. Il pre-eco vero è a banda larga.
			for (int b = 0; b < nBands; ++b) {
				float g = rawGains[b];
				if (b > 0) g = std::max(g, rawGains[b - 1]);
				if (b + 1 < nBands) g = std::max(g, rawGains[b + 1]);
				gains[b] = g;
				if (g < 1) changed = true;
			}
			if (changed) {
				// guadagno per bin: interpolazione lineare tra i centri di banda; fuori dalle bande 1
				for (int i = 0; i < bins; ++i) {
					if (i < edges[0] || i >= edges[nBands]) { binGain[i] = 1; continue; }
					if (i <= centres[0]) { binGain[i] = gains[0]; continue; }
					if (i >= centres[nBands - 1]) { binGain[i] = gains[nBands - 1]; continue; }
					int b = 0;
					while (b + 1 < nBands && centres[b + 1] < i) ++b;
					double r = (i - centres[b])/(centres[b + 1] - centres[b]);
					binGain[i] = float(gains[b] + (gains[b + 1] - gains[b])*r);
				}
			}
			float scale = olaScale/N;
			for (int c = 0; c < channels; ++c) {
				auto &sp = spectra[c];
				if (changed) {
					for (int i = 0; i < bins; ++i) sp[i] *= binGain[i];
					for (int i = 1; i < N/2; ++i) sp[N - i] = std::conj(sp[i]);
				}
				fft.ifft(sp.data(), time.data());
				for (int i = 0; i < N; ++i) acc[c][i] += time[i].real()*window[i]*scale;
			}
			changedRing[size_t((j - jStart)%overlap)] = changed;
			// I primi H campioni della finestra sono completi: nessun frame successivo li copre
			// (e nessun frame successivo li legge). Si riscrivono solo se un frame che li copre
			// è stato modificato.
			bool touched = false;
			for (char f : changedRing) touched = touched || f;
			int64_t base = centre - N/2;
			for (int c = 0; c < channels; ++c) {
				if (touched) {
					for (int i = 0; i < H; ++i) {
						int64_t idx = base + i;
						if (idx >= 0 && idx < outFrames) out[c][size_t(idx)] = acc[c][i];
					}
				}
				std::copy(acc[c].begin() + H, acc[c].end(), acc[c].begin());
				std::fill(acc[c].end() - H, acc[c].end(), 0.0f);
			}
		}
	}
};

} // namespace bs
