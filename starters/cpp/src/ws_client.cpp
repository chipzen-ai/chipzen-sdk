#include "ws_client.hpp"

#include <iostream>
#include <stdexcept>

#include <boost/asio/connect.hpp>
#include <boost/asio/ip/tcp.hpp>
#include <boost/asio/ssl.hpp>
#include <boost/beast/core.hpp>
#include <boost/beast/ssl.hpp>
#include <boost/beast/websocket.hpp>
#include <boost/beast/websocket/ssl.hpp>

namespace chipzen {

namespace asio = boost::asio;
namespace beast = boost::beast;
namespace websocket = beast::websocket;
namespace ssl = asio::ssl;
using tcp = asio::ip::tcp;

using PlainStream = websocket::stream<beast::tcp_stream>;
using TlsStream = websocket::stream<beast::ssl_stream<beast::tcp_stream>>;

struct WsClient::Impl {
    asio::io_context ioc;
    ssl::context tls_ctx{ssl::context::tls_client};
    std::unique_ptr<PlainStream> plain;  // exactly one of these is set once connected
    std::unique_ptr<TlsStream> tls;
    int close_code = 0;

    Impl() {
        // Verify the server's certificate against the system CA store
        // (the runtime image installs ca-certificates for this).
        tls_ctx.set_default_verify_paths();
        tls_ctx.set_verify_mode(ssl::verify_peer);
    }

    // Run `f` on whichever stream is connected.
    template <class F>
    void with_stream(F&& f) {
        if (tls) {
            f(*tls);
        } else if (plain) {
            f(*plain);
        } else {
            throw std::logic_error("WebSocket is not connected");
        }
    }
};

WsClient::WsClient() : impl_(std::make_unique<Impl>()) {}
WsClient::~WsClient() = default;

ParsedUrl parse_ws_url(const std::string& url) {
    ParsedUrl out;
    std::string rest;
    if (url.rfind("wss://", 0) == 0) {
        out.tls = true;
        rest = url.substr(6);
    } else if (url.rfind("ws://", 0) == 0) {
        rest = url.substr(5);
    } else {
        throw std::invalid_argument("not a ws:// or wss:// URL: " + url);
    }
    const auto slash = rest.find('/');
    const std::string authority = rest.substr(0, slash);
    out.target = slash == std::string::npos ? "/" : rest.substr(slash);

    // host[:port], with IPv6 literals in brackets: [::1]:8001
    const auto bracket = authority.find(']');
    const auto colon = authority.find(':', bracket == std::string::npos ? 0 : bracket);
    out.host = authority.substr(0, colon);
    if (!out.host.empty() && out.host.front() == '[') out.host = out.host.substr(1, out.host.size() - 2);
    out.port = colon == std::string::npos ? (out.tls ? "443" : "80") : authority.substr(colon + 1);
    if (out.host.empty()) throw std::invalid_argument("no host in URL: " + url);
    return out;
}

void WsClient::connect(const std::string& url, const WsOptions& options) {
    const ParsedUrl u = parse_ws_url(url);
    tcp::resolver resolver{impl_->ioc};
    const auto endpoints = resolver.resolve(u.host, u.port);

    // The Host header carries the port unless it is the scheme's default.
    const bool default_port = u.port == (u.tls ? "443" : "80");
    const std::string host_header = default_port ? u.host : u.host + ":" + u.port;

    // Extra handshake headers: User-Agent always, Sec-WebSocket-Protocol on
    // the External-API match gateway (it carries the bot token there).
    auto decorate = [options](websocket::request_type& req) {
        req.set(beast::http::field::user_agent, options.user_agent);
        if (!options.subprotocols.empty()) {
            req.set(beast::http::field::sec_websocket_protocol, options.subprotocols);
        }
    };

    if (u.tls) {
        auto ws = std::make_unique<TlsStream>(impl_->ioc, impl_->tls_ctx);
        beast::get_lowest_layer(*ws).connect(endpoints);
        // SNI, then check the certificate is for this host.
        if (!SSL_set_tlsext_host_name(ws->next_layer().native_handle(), u.host.c_str())) {
            throw std::runtime_error("could not set the TLS server name");
        }
        ws->next_layer().set_verify_callback(ssl::host_name_verification(u.host));
        ws->next_layer().handshake(ssl::stream_base::client);
        ws->set_option(websocket::stream_base::decorator(decorate));
        ws->handshake(host_header, u.target);
        ws->text(true);
        impl_->tls = std::move(ws);
    } else {
        auto ws = std::make_unique<PlainStream>(impl_->ioc);
        beast::get_lowest_layer(*ws).connect(endpoints);
        ws->set_option(websocket::stream_base::decorator(decorate));
        ws->handshake(host_header, u.target);
        ws->text(true);
        impl_->plain = std::move(ws);
    }
}

void WsClient::send(const std::string& text) {
    impl_->with_stream([&](auto& ws) { ws.write(asio::buffer(text)); });
}

std::optional<std::string> WsClient::recv() {
    std::optional<std::string> result;
    impl_->with_stream([&](auto& ws) {
        beast::flat_buffer buffer;
        for (;;) {
            beast::error_code ec;
            ws.read(buffer, ec);
            if (ec == websocket::error::closed) {
                std::cerr << "[ws] closed by server (code " << ws.reason().code << ")\n";
                return;
            }
            if (ec) {
                std::cerr << "[ws] connection lost: " << ec.message() << "\n";
                return;
            }
            if (ws.got_text()) {
                result = beast::buffers_to_string(buffer.data());
                return;
            }
            buffer.consume(buffer.size());  // the protocol is text-only; skip binary frames
        }
    });
    return result;
}

void WsClient::close() {
    try {
        impl_->with_stream([](auto& ws) {
            beast::error_code ec;
            if (ws.is_open()) ws.close(websocket::close_code::normal, ec);
        });
    } catch (const std::exception&) {
        // Not connected: nothing to close.
    }
}

int WsClient::close_code() const { return impl_->close_code; }

}  // namespace chipzen
