# AskSourceRAG 单机版 Jenkins 控制器镜像
# 基镜像自带 java + git；额外装 openssh-client（用于 SSH 到宿主机执行 deploy.sh）与 curl（健康校验）
FROM jenkins/jenkins:lts-jdk17

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
USER jenkins

# ---- 构建期预置插件：把 Pipeline / SSH Agent / Credentials Binding 打进镜像 ----
# 彻底绕开初始化向导的运行时联网下载（首尔机访问默认更新中心易抖动、批量安装常失败）。
# jenkins-plugin-cli 是官方镜像自带工具，会解析 plugins.txt 及其依赖，下载 .hpi 到镜像内。
COPY plugins.txt /usr/share/jenkins/ref/plugins.txt

# 可选：切更新中心镜像源。默认官方源；国内/网络差时构建传 --build-arg 覆盖为清华源。
#   docker build --build-arg JENKINS_UPDATE_CENTER=https://mirrors.tuna.tsinghua.edu.cn/jenkins/updates/update-center.json ...
ARG JENKINS_UPDATE_CENTER=https://updates.jenkins.io/current/update-center.json

RUN jenkins-plugin-cli \
      --plugin-file /usr/share/jenkins/ref/plugins.txt \
      --jenkins-update-center "${JENKINS_UPDATE_CENTER}" \
    && echo "✓ 插件已预置进镜像"
