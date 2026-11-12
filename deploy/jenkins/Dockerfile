# AskSourceRAG 单机版 Jenkins 控制器镜像
# 基镜像自带 java + git；额外装 openssh-client（用于 SSH 到宿主机执行 deploy.sh）与 curl（健康校验）
FROM jenkins/jenkins:lts-jdk17

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
USER jenkins
