// A small blocking WebSocket client (ws:// and wss://) on Boost.Beast.
//
// One WsClient is one connection, used from one thread. Beast answers the
// server's WebSocket-level pings by itself while recv() is waiting.
#pragma once

#include <memory>
#include <optional>
#include <string>

namespace chipzen {

struct WsOptions {
    std::string user_agent;  // the platform's edge refuses a handshake without one
    std::string subprotocols;  // Sec-WebSocket-Protocol value, empty for none
};

class WsClient {
public:
    WsClient();
    ~WsClient();
    WsClient(const WsClient&) = delete;
    WsClient& operator=(const WsClient&) = delete;

    // Connect and run the WebSocket handshake. Throws std::exception on failure.
    void connect(const std::string& url, const WsOptions& options);

    // Send one text frame. Throws on a broken connection.
    void send(const std::string& text);

    // The next text frame, or nullopt once the connection is closed or broken.
    std::optional<std::string> recv();

    // Send a normal close (code 1000). Never throws.
    void close();

    // The close code the server sent, or 0 if it sent none (yet).
    int close_code() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

// The parts of a ws:// or wss:// URL. Throws std::invalid_argument otherwise.
struct ParsedUrl {
    bool tls = false;
    std::string host;
    std::string port;
    std::string target;  // path + query, at least "/"
};
ParsedUrl parse_ws_url(const std::string& url);

}  // namespace chipzen
