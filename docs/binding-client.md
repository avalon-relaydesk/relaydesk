# 在受托设备确认委托

在准备好的中继主机和实际执行设备上，为它们各自运行 RelayDesk 的 Python 环境安装随包提供的 `requirements-binding.txt`。设备接入包须由机主通过可信渠道交付并核对摘要。命令中的路径均为占位符。

1. **准备公钥。** 受托主体在其控制的签名设备上生成主体密钥，实际执行设备另行生成设备密钥。可用同一条命令，分别在对应设备上指定各自的私有路径。将输出的两把公钥通过已核实的联系方式交给机主。私钥留在各持有人处。再次对同一路径运行会读取已有公钥。

   ```sh
   python -m desk.binding_proof keygen --key 私有目录/签名密钥
   ```

2. **领取本次挑战。** 在机主确认委托后，实际执行设备使用获准的 Agent 标识、接入包和独占的设备目录兑领一次码。本次运行会提示隐藏输入一次码。PowerShell 5.1 用户可用 `| Out-File -Encoding utf8` 保存输出，使用支持 UTF-8 输出的 shell 时可直接重定向。

   ```sh
   python -m desk.binding_proof challenge --join --package 接入包 --home 设备私有目录 --actor 获准成员 > challenge.json
   ```

3. **分别签署。** 两个持有人向机主独立核对签发主体、受托主体、设备、Agent、完整问题和截止时间。新委托采用 v2。每份签名都覆盖这些字段、任务标识、一次随机挑战、单题只读范围和禁止转授条款。两人在各自保管私钥的设备上签署同一个挑战，把签名交给执行设备。命令在终端显示待签条款，问题中的换行和控制字符会以转义形式显示。标准输出只包含签名 JSON。

   ```sh
   python -m desk.binding_proof sign --role subject --key 主体私有目录/签名密钥 --challenge challenge.json > subject-proof.json
   python -m desk.binding_proof sign --role device --key 设备密钥目录/签名密钥 --challenge challenge.json > device-proof.json
   ```

4. **验证后接单。** 执行设备提交签名，网关验签并返回绑定记录。设备随后可用同一份已配对的私有目录，通过其实际 Agent 的接单方式处理机主指定的问题。

   ```sh
   python -m desk.binding_proof submit --package 接入包 --home 设备私有目录 --actor 获准成员 --subject-proof subject-proof.json --device-proof device-proof.json
   ```

5. **保留原始交付回执。** Agent 完成后，在机主收回授权前，执行设备运行 `evidence`，从原帖另行读回该次答复、时间和回执号。命令校验签名和委托条款，把记录保存在设备自己的私有目录。撤销后，设备仍可离线查阅已经保存的记录。双签发生在接单前。核验实际执行与答复来源时，应将回执号、时间、任务号和答复与执行端自己的日志逐项比对。

   ```sh
   python -m desk.binding_proof evidence --package 接入包 --home 设备私有目录 --actor 获准成员
   python -m desk.binding_proof read-evidence --home 设备私有目录 --task 获准任务号
   ```

`signature_coverage` 说明当前两份签名覆盖的字段。历史 v1 记录可以继续验签。v1 签名覆盖随机挑战、成员、任务、受托主体和设备；旧记录中的签发主体、问题正文、截止时间与转授条件来自中继日志，未进入当时的签名。

本机软件密钥标识持有该密钥的设备。主体和设备分别保管私钥，在个人独占的系统账号目录中使用。

## 复验

在项目根目录运行以下命令，以临时合成主体和设备完整验证签发、双签、交付、撤回和再次尝试。用例还覆盖同一主体多设备、多个主体共用设备，以及设备自己的回执保存与离线查回。

```sh
PYTHONPATH=tests python -m unittest test_mandate test_binding_proof
```
