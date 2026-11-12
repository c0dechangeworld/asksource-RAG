// AskSourceRAG Jenkins 流水线 —— 单机版（Jenkins 与应用同处一台服务器）
//
// 模型：Jenkins 跑在容器里，通过 SSH 回「宿主机」以 deploy 用户执行 deploy/deploy.sh，
//       这样 git / docker compose 都在宿主机原生路径运行，规避容器 bind-mount 错位，
//       并复用 deploy.sh 的健康校验与失败自动回滚。
//
// 前置（详见 deploy/jenkins/SETUP.md 的「单机安装」章节）：
//   1) Jenkins 凭据（SSH Username with private key）：
//        github-ssh     —— 只读拉 GitHub
//        app-server-ssh —— 私钥对应、可 SSH 登录宿主机 deploy 用户
//   2) 宿主机已建 deploy 用户、加入 docker 组、authorized_keys 注入 Jenkins 公钥
//   3) 宿主机应用已初始化：/opt/asksourcerag 存在、.env 与 backend/keys 就位
//
// 注：本机构建检查（python 导入 / pnpm build）需额外工具链且吃内存，
//     单机 4G 下省略；compose build 失败会直接让流水线红，等效挡下构建期错误。

pipeline {
  agent any

  parameters {
    string(
      name: 'DEPLOY_REF',
      defaultValue: 'main',
      description: '要部署的分支/标签/commit。默认 main；回滚时填上一个已知良好的 commit SHA。'
    )
  }

  environment {
    REPO        = 'git@github.com:17628485335/asksource-RAG.git'
    GITHUB_CRED = 'github-ssh'        // Jenkins 凭据 ID
    APP_CRED    = 'app-server-ssh'    // Jenkins 凭据 ID
    APP_HOST    = 'host.docker.internal' // 由 compose 的 extra_hosts 解析到宿主机
    APP_USER    = 'deploy'            // 宿主机部署用户
    DEPLOY_DIR  = '/opt/asksourcerag' // 仓库在宿主机上的位置
    HEALTH_URL  = 'http://host.docker.internal/health'
  }

  options {
    // 注：timestamps() 需 Timestamper 插件；本机未装，故去掉（仅控制台时间戳，纯装饰，不影响流水线）
    disableConcurrentBuilds()          // 单机资源紧，严禁并发构建
    buildDiscarder(logRotator(numToKeepStr: '20'))
  }

  stages {
    stage('构建时间') {
      steps {
        // 不依赖 Timestamper 插件，直接用 shell 的 date 打印构建时刻（强制北京时区）
        sh 'echo "🕒 构建开始时间: $(TZ=Asia/Shanghai date "+%Y-%m-%d %H:%M:%S %Z")"'
        script {
          env.BUILD_TIME = sh(script: 'TZ=Asia/Shanghai date "+%Y-%m-%d %H:%M:%S %Z"', returnStdout: true).trim()
          currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.DEPLOY_REF} · ${env.BUILD_TIME}"
        }
      }
    }

    stage('检出代码') {
      steps {
        git branch: 'main', url: env.REPO, credentialsId: env.GITHUB_CRED
        script {
          env.SHORT_SHA = sh(script: 'git rev-parse --short HEAD', returnStdout: true).trim()
          currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.DEPLOY_REF} @${env.SHORT_SHA}"
        }
      }
    }

    stage('部署到宿主机') {
      steps {
        // sshagent 临时注入私钥，凭据不落盘
        sshagent(credentials: [env.APP_CRED]) {
          // 用 withEnv 把 Groovy 的 params.DEPLOY_REF 导出成 shell 环境变量，
          // 避免 ${params.x} 这种带点的表达式被原样丢给 /bin/sh 导致 Bad substitution
          withEnv(["DEPLOY_REF=${params.DEPLOY_REF}"]) {
            sh '''
              set -e
              ssh -o StrictHostKeyChecking=no -o ServerAliveInterval=15 \
                "${APP_USER}@${APP_HOST}" \
                "cd '${DEPLOY_DIR}' && ./deploy/deploy.sh '${DEPLOY_REF}'"
            '''
          }
        }
      }
    }

    stage('外部健康校验') {
      steps {
        sh '''
          set -e
          for i in 1 2 3 4 5 6; do
            code=$(curl -s -o /dev/null -w "%{http_code}" "${HEALTH_URL}" || echo 000)
            if [ "$code" = "200" ]; then echo "✓ /health OK"; exit 0; fi
            echo "等待服务就绪 ... ($i, code=$code)"; sleep 5
          done
          echo "✗ 健康校验失败（deploy.sh 应已自动回滚到上一版本）"; exit 1
        '''
      }
    }
  }

  post {
    success { echo "✅ 部署成功：${params.DEPLOY_REF} @${env.SHORT_SHA}（构建时间 ${env.BUILD_TIME}）" }
    failure {
      echo "❌ 失败。回滚：用参数 DEPLOY_REF 填上一个良好 commit 重新触发即可（deploy.sh 也会自动回滚）。"
    }
  }
}
