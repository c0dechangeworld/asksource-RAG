// AskSourceRAG Jenkins 流水线（策略 A：Jenkins 经 SSH 触发应用服务器就地构建部署）
//
// 前置（详见 deploy/jenkins/SETUP.md）：
//   1) Jenkins 装插件：Pipeline、SSH Agent、Credentials Binding、(可选) GitHub Integration
//   2) 两个 SSH 凭据（类型 SSH Username with private key）：
//        github-ssh     —— 只读拉取 GitHub 仓库
//        app-server-ssh —— 登录应用服务器的部署用户（如 deploy）
//   3) 应用服务器已 git clone 到 DEPLOY_DIR，且 .env / backend/keys 就位（不入 Git，Jenkins 不覆盖）
//
// 说明：真正在生产执行的是服务器上的 deploy/deploy.sh，本文件只做编排与校验。

pipeline {
  agent any

  parameters {
    string(
      name: 'DEPLOY_REF',
      defaultValue: 'main',
      description: '要部署的分支/标签/commit。默认 main；回滚时填上一个已知良好的 commit SHA。'
    )
    booleanParam(
      name: 'SKIP_CHECKS',
      defaultValue: false,
      description: '跳过本地构建校验（仅在急需部署且改动很小时使用）'
    )
  }

  environment {
    REPO        = 'git@github.com:17628485335/asksource-RAG.git'
    GITHUB_CRED = 'github-ssh'        // Jenkins 凭据 ID
    APP_CRED    = 'app-server-ssh'    // Jenkins 凭据 ID
    APP_HOST    = 'your.server.ip'    // 应用服务器地址（建议内网 IP）
    APP_USER    = 'deploy'            // 服务器部署用户
    DEPLOY_DIR  = '/opt/asksourcerag' // 仓库在服务器上的位置
    HEALTH_URL  = "http://your.server.ip/health"
  }

  options {
    timestamps()
    disableConcurrentBuilds()
    buildDiscarder(logRotator(numToKeepStr: '20'))
  }

  stages {
    stage('检出代码') {
      steps {
        git branch: 'main', url: env.REPO, credentialsId: env.GITHUB_CRED
        script {
          env.SHORT_SHA = sh(script: 'git rev-parse --short HEAD', returnStdout: true).trim()
          currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.DEPLOY_REF} @${env.SHORT_SHA}"
        }
      }
    }

    stage('后端检查') {
      when { expression { !params.SKIP_CHECKS } }
      steps {
        dir('backend') {
          sh '''
            set -e
            python3 -m venv .venv-ci && . .venv-ci/bin/activate
            pip install -q -r requirements.txt
            python -c "import app.main"      # 能导入即挡下语法/依赖错误
          '''
        }
      }
    }

    stage('前端构建校验') {
      when { expression { !params.SKIP_CHECKS } }
      steps {
        dir('frontend') {
          sh '''
            set -e
            # Node 25+/26 镜像常不再内置 corepack，统一用 npm 装 pnpm（版本锁 9）
            npm install -g pnpm@9
            pnpm install --frozen-lockfile
            pnpm build
          '''
        }
      }
    }

    stage('部署到服务器') {
      steps {
        // 用 sshagent 包住：把私钥临时注入 ssh-agent，凭据不落盘
        sshagent(credentials: [env.APP_CRED]) {
          sh '''
            set -e
            ssh -o StrictHostKeyChecking=no "${APP_USER}@${APP_HOST}" "
              cd '${DEPLOY_DIR}' &&
              ./deploy/deploy.sh '${params.DEPLOY_REF}'
            "
          '''
        }
      }
    }

    stage('健康校验') {
      steps {
        sh '''
          set -e
          for i in 1 2 3 4 5 6; do
            code=$(curl -s -o /dev/null -w "%{http_code}" "${HEALTH_URL}" || echo 000)
            if [ "$code" = "200" ]; then echo "✓ /health OK"; exit 0; fi
            echo "等待服务就绪 ... ($i, code=$code)"; sleep 5
          done
          echo "✗ 健康校验失败"; exit 1
        '''
      }
    }
  }

  post {
    success { echo "✅ 部署成功：${params.DEPLOY_REF} @${env.SHORT_SHA}" }
    failure {
      echo "❌ 失败。回滚办法：用参数 DEPLOY_REF 填上一个良好 commit 重新触发本流水线即可。"
      // 可在此接邮件/Slack/钉钉通知，例如：
      // slackSend(channel:'#deploy', message:"AskSourceRAG 部署失败 #${env.BUILD_NUMBER}")
    }
  }
}
