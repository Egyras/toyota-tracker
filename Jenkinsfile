pipeline {
    agent any

    environment {
        IMAGE        = 'vaikis/toyota-tracker'
        TAG          = 'latest'
    }

    options {
        // One build at a time. While a build waits for a free Jenkins slot, polling
        // would otherwise start another one for the same commit every minute.
        disableConcurrentBuilds()
    }

    triggers {
        pollSCM('* * * * *')
        // Monday morning: rebuild with the newest base image and system packages, even
        // if the code has not changed. Monday, because OS_WEEK below changes then.
        cron('H 4 * * 1')
    }

    stages {

        stage('Checkout') {
            steps {
                checkout scm
                echo "Building commit ${env.GIT_COMMIT?.take(8)} on ${env.GIT_BRANCH}"
            }
        }

        stage('Build image') {
            steps {
                sh """
                    docker build --pull \
                        --build-arg OS_WEEK=\$(date +%G-%V) \
                        -t ${IMAGE}:${TAG} \
                        -t ${IMAGE}:build-${env.BUILD_NUMBER} \
                        .
                """
            }
        }

        // Inside the built image: the Jenkins agent has no Python.
        stage('Test') {
            steps {
                sh """
                    docker run --rm ${IMAGE}:build-${env.BUILD_NUMBER} python /app/tests/test_ship_log.py
                    docker run --rm ${IMAGE}:build-${env.BUILD_NUMBER} python /app/tests/test_ev.py
                """
            }
        }

        stage('Push to Docker Hub') {
            steps {
                withCredentials([usernamePassword(
                    credentialsId: 'dockerhub',
                    usernameVariable: 'DOCKER_USER',
                    passwordVariable: 'DOCKER_PASS'
                )]) {
                    sh """
                        echo "\$DOCKER_PASS" | docker login -u "\$DOCKER_USER" --password-stdin
                        docker push ${IMAGE}:${TAG}
                        docker push ${IMAGE}:build-${env.BUILD_NUMBER}
                        docker logout
                    """
                }
            }
        }

        stage('Deploy on TrueNAS') {
            steps {
                withCredentials([usernamePassword(
                    credentialsId: 'dockerhub',
                    usernameVariable: 'DOCKER_USER',
                    passwordVariable: 'DOCKER_PASS'
                )]) {
                sh """
                    set -eu
                    echo "\$DOCKER_PASS" | docker login -u "\$DOCKER_USER" --password-stdin
                    docker pull ${IMAGE}:${TAG}

                    docker stop toyota-tracker toyota-scraper 2>/dev/null || true
                    docker rm   toyota-tracker toyota-scraper 2>/dev/null || true

                    OLDPORT=\$(docker ps -q --filter publish=8889)
                    if [ -n "\$OLDPORT" ]; then
                        docker stop \$OLDPORT || true
                        docker rm   \$OLDPORT || true
                    fi

                    # Left over from the browser scraper, which the ship log replaced.
                    docker network rm toyota-internal toyota-egress 2>/dev/null || true

                    docker run -d \
                        --name    toyota-tracker \
                        --restart unless-stopped \
                        --init \
                        --cap-drop=ALL \
                        --security-opt no-new-privileges \
                        --pids-limit 256 \
                        --memory 1g \
                        -p        8889:8080 \
                        -e        DB_PATH=/data/stats.db \
                        -v        toyota-tracker-data:/data \
                        ${IMAGE}:${TAG}

                    sleep 5
                    docker exec toyota-tracker python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=10).read().decode())"

                    echo "Deployed ${IMAGE}:${TAG} as build #${env.BUILD_NUMBER}"
                """
                }
            }
        }
    }

    post {
        always {
            sh 'docker image prune -f --filter "dangling=true" || true'
        }
        success {
            // Clean up old tags on Docker Hub — keep only 'latest' and current build.
            withCredentials([usernamePassword(
                credentialsId: 'dockerhub',
                usernameVariable: 'DOCKER_USER',
                passwordVariable: 'DOCKER_PASS'
            )]) {
                sh """
                    set +e
                    REPO="${IMAGE}"
                    KEEP_BUILD="build-${env.BUILD_NUMBER}"
                    echo "Cleaning Docker Hub — keeping: latest, \$KEEP_BUILD"

                    # Use docker container since Jenkins agent has no python
                    TOKEN=\$(docker run --rm -e DOCKER_USER -e DOCKER_PASS ${IMAGE}:${TAG} python -c '
import urllib.request, json, os
data = json.dumps({"username": os.environ["DOCKER_USER"], "password": os.environ["DOCKER_PASS"]}).encode()
req = urllib.request.Request("https://hub.docker.com/v2/users/login/", data=data, headers={"Content-Type": "application/json"})
print(json.load(urllib.request.urlopen(req))["token"])
')

                    if [ -z "\$TOKEN" ]; then echo "Hub login failed, skipping cleanup"; exit 0; fi

                    # Get tags with their digests, delete images by digest
                    CLEANUP_SCRIPT=\$(cat <<'PYEOF'
import urllib.request, json, sys, os
keep = set(os.environ.get('KEEP_TAGS', '').split(','))
repo = os.environ['HUB_REPO']
token = os.environ['HUB_TOKEN']
hdr = {'Authorization': 'Bearer ' + token}

req = urllib.request.Request(
    'https://hub.docker.com/v2/repositories/' + repo + '/tags/?page_size=100',
    headers=hdr)
tags = json.load(urllib.request.urlopen(req)).get('results', [])

deleted = 0
for t in tags:
    name = t['name']
    if name in keep:
        print('  keeping: ' + name)
        continue
    print('  deleting: ' + name)
    try:
        dreq = urllib.request.Request(
            'https://hub.docker.com/v2/repositories/' + repo + '/tags/' + name + '/',
            method='DELETE', headers=hdr)
        urllib.request.urlopen(dreq)
        deleted += 1
    except Exception as e:
        print('    failed: ' + str(e))
print('  removed ' + str(deleted) + ' tags (images GC by Hub automatically)')
PYEOF
)
                    docker run --rm \
                        -e HUB_TOKEN="\$TOKEN" \
                        -e HUB_REPO="\$REPO" \
                        -e KEEP_TAGS="latest,\$KEEP_BUILD" \
                        ${IMAGE}:${TAG} python -c "\$CLEANUP_SCRIPT"
                    echo "Hub cleanup done"
                """
            }
            echo "✅ Build #${env.BUILD_NUMBER} deployed — http://192.168.8.211:8889"
        }
        failure {
            echo "❌ Build #${env.BUILD_NUMBER} failed"
        }
    }
}