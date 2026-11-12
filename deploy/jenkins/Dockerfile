# AskSourceRAG 单机版 Jenkins 控制器镜像
# 基镜像自带 java + git；额外装 openssh-client（用于 SSH 到宿主机执行 deploy.sh）与 curl（健康校验）
# 基镜像用 lts-jdk21（当前 LTS 2.580.x）：jdk17 这条 LTS 线封顶在 2.541.3，
# 而 Pipeline 系插件已将最低 core 提到 2.555/2.568，2.541 会报 prerequisites not met。
FROM jenkins/jenkins:lts-jdk21

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
USER jenkins

# ---- 构建期预置插件：把 Pipeline / SSH Agent / Credentials Binding 打进镜像 ----
# 彻底绕开初始化向导的运行时联网下载（首尔机访问默认更新中心易抖动、批量安装常失败）。
# jenkins-plugin-cli 是官方镜像自带工具，会解析 plugins.txt 及其依赖，下载 .hpi 到镜像内。
COPY plugins.txt /usr/share/jenkins/ref/plugins.txt

# 可选：切更新中心镜像源。**默认留空**→ 用镜像内置的官方更新中心（版本匹配、最稳）。
# 仅当确实需要镜像加速（如国内机）才通过 --build-arg 覆盖；注意 current/update-center.json 会 307 重定向，CLI 处理不稳，不推荐显式传。
#   docker build --build-arg JENKINS_UPDATE_CENTER=https://mirrors.example.com/.../update-center.json ...
ARG JENKINS_UPDATE_CENTER=

RUN if [ -n "${JENKINS_UPDATE_CENTER}" ]; then \
      jenkins-plugin-cli \
        --plugin-file /usr/share/jenkins/ref/plugins.txt \
        --jenkins-update-center "${JENKINS_UPDATE_CENTER}"; \
    else \
      jenkins-plugin-cli \
        --plugin-file /usr/share/jenkins/ref/plugins.txt; \
    fi \
    && echo "✓ 插件已预置进镜像"
