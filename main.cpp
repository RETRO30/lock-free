#include "position.hpp"
#include "versioned_stack.hpp"

#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdlib>
#include <exception>
#include <iostream>
#include <latch>
#include <mutex>
#include <stdexcept>
#include <string_view>
#include <thread>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <psapi.h>
#endif

namespace
{
    using Stack = lock_free::VersionedStack<lock_free::Position>;
    using Clock = std::chrono::steady_clock;
    using namespace std::chrono_literals;

    constexpr std::size_t reader_count = 4;
    constexpr auto default_duration = 300s;
    constexpr unsigned int seed = 42;
    constexpr int max_batch = 8;
    constexpr int intervals = 32;
    constexpr int point_count = intervals + 1;
    constexpr double last_x = 4.0;
    constexpr double step = last_x / intervals;

    double parabola(double x)
    {
        return x * (last_x - x);
    }

    std::chrono::seconds read_duration(int argc, char **argv)
    {
        if (argc == 1)
            return default_duration;
        if (argc != 3 || std::string_view(argv[1]) != "--seconds")
            throw std::invalid_argument("Usage: lock_free_demo [--seconds POSITIVE_INTEGER]");

        const std::string_view argument(argv[2]);
        int seconds = 0;
        const auto [end, error] = std::from_chars(argument.data(), argument.data() + argument.size(), seconds);
        if (error != std::errc{} || end != argument.data() + argument.size() || seconds <= 0)
            throw std::invalid_argument("--seconds must be a positive integer");
        return std::chrono::seconds(seconds);
    }

    class Writer
    {
    public:
        explicit Writer(Stack &stack) : stack_(stack)
        {
        }

        void fill()
        {
            std::srand(seed);
            append(point_count);
        }

        void run_batch()
        {
            const int count = std::min(size_, 1 + std::rand() % max_batch);
            for (int i = 0; i < count; ++i)
            {
                if (!stack_.pop())
                    throw std::runtime_error("Unexpected empty stack");
            }
            size_ -= count;
            pops += count;
            append(1 + std::rand() % max_batch);
        }

        Stack::Uint pushes = 0;
        Stack::Uint pops = 0;

    private:
        void append(int count)
        {
            const int end = std::min(size_ + count, point_count);
            pushes += end - size_;
            for (; size_ < end; ++size_)
            {
                const double x = size_ * step;
                stack_.push({x, parabola(x)});
            }
        }

        Stack &stack_;
        int size_ = 0;
    };

    class Reader
    {
    public:
        void run(Stack &stack, std::size_t id, Stack::Uint previous_version,
                 const std::atomic<bool> &done, std::stop_token stop)
        {
            while (!stop.stop_requested() && !done.load(std::memory_order_relaxed))
            {
                const Stack::VersionedNodePointer snapshot = stack.begin_read(id);
                if (snapshot.version != previous_version)
                {
                    ++versions;
                    if (snapshot.version < previous_version || !is_consistent(snapshot.head))
                        ++errors;
                    previous_version = snapshot.version;
                }
                stack.end_read(id);
                ++acquisitions;
                if (acquisitions % 256 == 0)
                    progress.store(acquisitions, std::memory_order_relaxed);
            }
            progress.store(acquisitions, std::memory_order_relaxed);
        }

        std::atomic<Stack::Uint> progress{0};
        Stack::Uint acquisitions = 0;
        Stack::Uint versions = 0;
        Stack::Uint errors = 0;

    private:
        static bool is_consistent(const Stack::Node *node)
        {
            if (node == nullptr)
                return true;

            double expected_x = node->data.x;
            for (; node != nullptr; node = node->next)
            {
                const lock_free::Position &point = node->data;
                if (!(point.x >= 0.0 && point.x <= last_x) ||
                    point.x != expected_x || point.y != parabola(point.x))
                {
                    return false;
                }
                expected_x -= step;
            }
            return expected_x == -step;
        }
    };

    void write_sample(Clock::duration elapsed, std::string_view phase, const Writer &writer,
                      const Reader (&readers)[reader_count], const Stack::MemoryStatistics &memory)
    {
        std::cout << "sample," << std::chrono::duration_cast<std::chrono::milliseconds>(elapsed).count()
                  << ',' << phase << ',' << writer.pushes << ',' << writer.pops;
        for (const Reader &reader : readers)
            std::cout << ',' << reader.progress.load(std::memory_order_relaxed);
        std::cout << ',' << memory.active_nodes
                  << ',' << memory.retired_states << ',' << memory.retired_nodes << ',' << memory.object_bytes
                  << ',' << memory.peak_retired_states << ',' << memory.peak_retired_nodes
                  << ',' << memory.peak_object_bytes << '\n';
    }

#ifdef _WIN32
    std::size_t peak_working_set()
    {
        PROCESS_MEMORY_COUNTERS counters{};
        if (!GetProcessMemoryInfo(GetCurrentProcess(), &counters, sizeof(counters)))
            throw std::runtime_error("GetProcessMemoryInfo failed");
        return counters.PeakWorkingSetSize;
    }
#endif
}

int main(int argc, char **argv) try
{
    const auto duration = read_duration(argc, argv);
    const Stack::AtomicVersionedNodePointer state{nullptr};
    const bool is_lock_free = state.is_lock_free();
    std::cout << std::boolalpha << "is_lock_free(): " << is_lock_free << std::endl;

    Stack stack(reader_count);
    const Stack::Uint initial_version = stack.begin_read(0).version;
    stack.end_read(0);

    std::atomic<bool> done{false};
    std::latch ready(reader_count);
    std::mutex start_mutex;
    std::condition_variable_any start_signal;
    bool started = false;
    Reader readers[reader_count];
    std::jthread threads[reader_count];
    for (std::size_t i = 0; i < reader_count; ++i)
    {
        threads[i] = std::jthread([&, i](std::stop_token stop)
        {
            {
                std::unique_lock lock(start_mutex);
                ready.count_down();
                if (!start_signal.wait(lock, stop, [&] { return started; }))
                    return;
            }
            readers[i].run(stack, i, initial_version, done, stop);
        });
    }
    ready.wait();

    Writer writer(stack);
    std::cout << "Settings: " << duration.count() << " s, " << reader_count
              << " readers, " << point_count << " max points, step " << step
              << ", seed " << seed << ", batch limit " << max_batch << '\n';
    std::cout << "Object sizes (bytes): point " << sizeof(lock_free::Position) << ", node " << sizeof(Stack::Node)
              << ", version " << sizeof(Stack::VersionedNodePointer)
              << ", retired entry " << Stack::retired_entry_bytes() << '\n';
    std::cout << "sample_header,elapsed_ms,phase,pushes,pops";
    for (std::size_t i = 1; i <= reader_count; ++i)
        std::cout << ",reader_" << i << "_reads";
    std::cout << ",active_nodes,retired_states,retired_nodes,object_bytes,peak_retired_states,peak_retired_nodes,"
                 "peak_object_bytes\n";
    write_sample(0ms, "start", writer, readers, stack.memory_statistics());

    const auto utc_start = std::chrono::system_clock::now();
    const auto start = Clock::now();
    const auto deadline = start + duration;
    auto next_sample = start + 1s;
    {
        std::lock_guard lock(start_mutex);
        started = true;
    }
    start_signal.notify_all();
    writer.fill();
    auto now = Clock::now();
    while (now < deadline)
    {
        writer.run_batch();
        now = Clock::now();
        if (now >= next_sample && now < deadline)
        {
            write_sample(now - start, "load", writer, readers, stack.memory_statistics());
            next_sample = now + 1s;
        }
    }
    done.store(true, std::memory_order_relaxed);
#ifdef _WIN32
    const auto peak_bytes = peak_working_set();
#endif
    const auto elapsed = now - start;
    write_sample(elapsed, "load_end", writer, readers, stack.memory_statistics());

    for (std::jthread &thread : threads)
        thread.join();

    stack.collect_garbage();
    const auto final_memory = stack.memory_statistics();
    write_sample(Clock::now() - start, "after_cleanup", writer, readers, final_memory);
    std::cout << "start_utc_ms,"
              << std::chrono::duration_cast<std::chrono::milliseconds>(utc_start.time_since_epoch()).count() << '\n'
              << "load_elapsed_ms," << std::chrono::duration_cast<std::chrono::milliseconds>(elapsed).count() << '\n';
#ifdef _WIN32
    std::cout << "peak_working_set_bytes," << peak_bytes << '\n';
#endif

    const Stack::Uint versions = stack.begin_read(0).version - initial_version;
    stack.end_read(0);
    std::cout << "Writer: " << writer.pushes << " pushes, " << writer.pops << " pops, "
              << versions << " versions\n";
    std::cout << "Retired after cleanup: " << final_memory.retired_states << " states, "
              << final_memory.retired_nodes << " nodes\n";

    bool passed = is_lock_free && elapsed >= duration && writer.pops > 0
                  && versions == writer.pushes + writer.pops
                  && final_memory.active_nodes == writer.pushes - writer.pops
                  && final_memory.active_nodes <= point_count;
    for (std::size_t i = 0; i < reader_count; ++i)
    {
        const Reader &reader = readers[i];
        std::cout << "Reader " << i + 1 << ": " << reader.acquisitions << " reads, "
                  << reader.versions << " checked versions, " << reader.errors << " errors\n";
        passed = passed && reader.versions > 0 && reader.errors == 0;
    }
    return passed ? EXIT_SUCCESS : EXIT_FAILURE;
}
catch (const std::exception &error)
{
    std::cerr << error.what() << '\n';
    return EXIT_FAILURE;
}
