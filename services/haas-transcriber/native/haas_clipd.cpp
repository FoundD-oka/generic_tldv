// haas-clipd: keeps a Haas GGUF model loaded and transcribes clips sent over stdin.
//
// Built from Haas-ASR's ondevice/gguf sources (see CMakeLists.txt) so the model is loaded
// once: haas-gguf loads it on every call (about 1.4 s), too slow for the Bot, which sends
// each speaker's audio once a second. Parts are adapted from its src/main.cpp (Apache-2.0,
// https://github.com/third-intelligence/Haas-ASR).
//
// Protocol: prints READY once the model is loaded. Then, for every clip, reads a
// little-endian uint32 sample count followed by that many float32 samples (mono, at the
// model's sample rate, at most 60 s) and prints one line: the text, with line breaks and
// tabs as spaces, or "ERROR<TAB>message" if the clip could not be read. A count of 0 or the
// end of stdin stops it. Decoding is as haas-gguf's offline path for one chunk (clips over
// 30 s are refused: the caller splits them).

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <exception>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "ggml.h"

#include "boosting.h"
#include "decoder.h"
#include "encoder.h"
#include "mel.h"
#include "model.h"
#include "tokenizer.h"

namespace {

constexpr double kMaxClipSeconds = 30.0;

struct Options {
    std::string model, mode, backend = "auto";
    std::vector<std::string> words;
    std::optional<float> alpha;
    int threads = (int)std::min(16u, std::max(1u, std::thread::hardware_concurrency()));
};

Options parse(int argc, char **argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::string a = argv[i];
        auto value = [&]() -> std::string {
            if (i + 1 >= argc) throw std::runtime_error(a + " needs a value");
            return argv[++i];
        };
        if (a == "-m" || a == "--model") o.model = value();
        else if (a == "--mode") o.mode = value();
        else if (a == "--word") o.words.push_back(value());
        else if (a == "--alpha") o.alpha = std::stof(value());
        else if (a == "-t" || a == "--threads") o.threads = std::max(1, std::stoi(value()));
        else if (a == "--backend") o.backend = value();
        else throw std::runtime_error("unknown option " + a);
    }
    if (o.model.empty())
        throw std::runtime_error("usage: haas-clipd -m model.gguf [--mode M] [--word W ...] [--alpha A] [-t N] [--backend B]");
    return o;
}

void quiet_log(ggml_log_level level, const char *text, void *) {
    static ggml_log_level last = GGML_LOG_LEVEL_NONE;
    if (level != GGML_LOG_LEVEL_CONT) last = level;
    if (last >= GGML_LOG_LEVEL_WARN) std::fputs(text, stderr);
}

std::string one_line(std::string text) {
    for (char &c : text)
        if (c == '\n' || c == '\r' || c == '\t') c = ' ';
    return text;
}

void print_line(const std::string &line) {
    std::fwrite(line.data(), 1, line.size(), stdout);
    std::fputc('\n', stdout);
    std::fflush(stdout);
}

}  // namespace

int main(int argc, char **argv) {
    try {
        const Options o = parse(argc, argv);
        ggml_log_set(quiet_log, nullptr);
        Model model;
        load_model(model, o.model, o.backend, o.threads);
        const int rate = model.hp.sample_rate;
        const std::vector<float> mode_vec = mode_vector(model, o.mode);
        const std::vector<float> film;  // no focus speaker

        std::unique_ptr<Vocabulary> vocab;
        std::unique_ptr<TextEncoder> text_enc;
        std::unique_ptr<BoostingTree> boost;
        if (!o.words.empty()) {
            vocab = std::make_unique<Vocabulary>(Vocabulary::parse(o.words, o.alpha));
            if (!vocab->empty()) {
                text_enc = std::make_unique<TextEncoder>(model);
                boost = std::make_unique<BoostingTree>(*vocab, *text_enc);
            }
        }

        print_line("READY");
        const uint32_t max_samples = (uint32_t)(60 * rate);
        std::vector<float> audio;
        for (;;) {
            uint32_t count = 0;  // little-endian hosts only, as the samples
            const size_t got = std::fread(&count, 1, sizeof(count), stdin);
            if (got == 0 || count == 0) break;
            if (got != sizeof(count)) throw std::runtime_error("truncated clip length on stdin");
            if (count > max_samples) throw std::runtime_error("clip over 60 s on stdin");
            audio.resize(count);
            if (std::fread(audio.data(), sizeof(float), count, stdin) != count)
                throw std::runtime_error("truncated clip on stdin");
            try {
                if (count > (uint32_t)(kMaxClipSeconds * rate)) throw std::runtime_error("clip over 30 s");
                // Too short for two mel frames: no text, as haas-gguf's live path.
                if (count < 2 * (uint32_t)model.hp.hop_length) {
                    print_line("");
                    continue;
                }
                int mel_frames = 0;
                const std::vector<float> mel = log_mel(model, audio, mel_frames);
                const EncoderResult enc = run_encoder(model, mel, mel_frames, film, false);
                const std::vector<int> ids = greedy_decode(model, enc.projected, enc.frames, mode_vec);
                std::string text = detokenize(model, ids);
                if (vocab && boost) {
                    const std::vector<int> bids =
                        greedy_decode(model, enc.projected, enc.frames, mode_vec, boost.get());
                    text = choose_boosted(text, detokenize(model, bids), audio.data(), audio.size(), rate, *vocab);
                }
                print_line(one_line(text));
            } catch (const std::exception &e) {
                print_line("ERROR\t" + one_line(e.what()));
            }
        }
        return 0;
    } catch (const std::exception &e) {
        std::fprintf(stderr, "error: %s\n", e.what());
        return 1;
    }
}
