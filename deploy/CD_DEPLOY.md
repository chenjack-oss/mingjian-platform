# CD 部署（手动触发）与 CI 闸门说明

## CI（`.github/workflows/ci.yml`）
每次 push / PR 到 master/main 自动跑：
1. `compileall` 语法自检
2. `pytest tests/ -q`（当前 **182** 项，A 类用例）
3. **安全离线评测** `python scripts/security_eval.py --offline`
   - danger 走 `capability_gate.preflight`，authz 走 `authz.gateway.check_tool_permission`
   - 零 LLM、秒级；失败即红
4. `python -m tests.run_scripts`（8 个脚本式自检 B 类）
5. 密钥形态扫描（禁止 `sk-...` 真 Key 进仓）
6. 上传 `junit-pytest.xml` + `security-eval-report` artifact

## CD（`.github/workflows/deploy.yml`，仅手动触发）
不自动在 push 时部署（生产变更需人确认，且先保证 CI 绿）。流程：
1. Settings → Secrets 配 `DEPLOY_HOST`、`DEPLOY_USER`、`DEPLOY_SSH_KEY`、可选 `DEPLOY_DIR`
2. Actions → `CD Deploy (manual)` → Run workflow
3. 脚本动作：
   - 打包含 `src tests scripts deploy docs requirements*.txt Dockerfile ...`
     （**排除 `.env`、`docker-compose.yml`、`.data`、`.venv`** —— 服务端路径/密钥不能被覆盖）
   - 服务端备份：`mingjian-platform_code_backup_<ts>.tar.gz` + `pg_dump` 到 `mingjian_db_backup_<ts>.sql.gz`
   - 解压覆盖代码 → `docker compose build`（除非勾 skip_build）→ `up -d`
   - `curl /health` 断言 `"status":"ok"`

## 回滚
```bash
cd /home/ubuntu
# 代码
sudo rm -rf mingjian-platform/src mingjian-platform/scripts ...
sudo tar -xzf mingjian-platform_code_backup_<ts>.tar.gz --strip-components=1 -C mingjian-platform \
     mingjian-platform/src mingjian-platform/tests mingjian-platform/scripts
# DB（危险，确认后）
gunzip -c mingjian_db_backup_<ts>.sql.gz | sudo docker exec -i mingjian-platform-postgres psql -U mingjian -d mingjian
cd mingjian-platform && sudo docker compose up -d --build
```
