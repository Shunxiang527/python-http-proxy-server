# 基于 Python Socket 的轻量级 HTTP 代理服务器设计与实现

计算机网络小组作业  
组员：王振卓、张琛、李顺翔

## 功能

- HTTP 正向代理。将客户端的完整 HTTP URL 解析为主机、端口和资源路径，并转发请求与源站响应。
- 支持 GET、HEAD、POST 等常见方法，以及按 Content-Length 或 chunked 编码传送的请求体。
- 支持 HTTPS 的 CONNECT 隧道。代理双向转发 TCP 字节，TLS 由客户端与源站协商。
- 每客户端连接由独立线程处理。支持请求头检查、超时和网关错误处理。

## 启动

需要 Python 3.10 或更高版本，运行依赖均来自标准库。在工程目录打开命令行：

    python proxy.py --port 8888

程序监听 127.0.0.1:8888，按 Ctrl+C 停止。端口占用时可通过 --port 指定其他端口。

## 本机演示

另开一个窗口，启动一个本机 HTTP 源站：

    python -m http.server 8000 --bind 127.0.0.1

再通过代理请求该源站。Windows 示例：

    curl.exe --noproxy "example.invalid" -x http://127.0.0.1:8888 -i http://127.0.0.1:8000/

curl 将收到源站响应，响应头包含 Via，代理日志显示 GET、目标端口及返回状态。实验结束后按 Ctrl+C 停止两个服务。

## 自动验证

    python -B -m unittest discover -s tests -v

测试在本机创建临时 HTTP 源站、TCP 回显服务和独立代理。默认监听地址为回环地址，测试互不占用固定端口。

## 实验范围

浏览器到代理使用 HTTP/1.0 或 HTTP/1.1，每个普通 HTTP 客户端连接处理一组请求和响应。请求体上限为 1 MiB，单行和请求头总大小分别限制为 8 KiB 和 32 KiB，连接与阻塞 I/O 的默认超时为 10 秒。当前实验覆盖报文转发与 CONNECT 隧道。持久连接复用、WebSocket 升级、缓存和代理认证留作后续扩展。
