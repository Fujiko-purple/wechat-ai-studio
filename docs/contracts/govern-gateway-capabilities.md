# 固定治理模型的档位与窗口

适用于[人工治理任务](manual-governance.md)的固定通道，沿用[任务模型选择边界](../adr/ADR-037-governance-model-selection.md)。账号分阶段链和自选服务仍按该账号已登记的档位工作。

## 读取时机

- 打开任务页、换群或查看历史只读取本机已有状态。未核对时显示默认，点击推理强度后才读取固定网关清单。手动「刷新档位」会重新读取。跨群复用的是本机模型声明，不含任何群数据。
- `POST /api/govern/options` 传空对象时不访问网关。只有 `{account, room, refresh_gateway: true}` 会在核对账号群后读取一次固定通道模型清单。返回模型编号、档位、声明状态和窗口信息。另一个互斥的 `{account, room, prepare_comparison: [id, ...]}` 只在本机核对比对名单，打开比对链接无需访问网关。
- 请求只使用既定本机回环网关的 `GET /models` 与已配置的授权，不携带群信息、任务或提示词。禁用环境代理和重定向，超时参数 3 秒，响应上限 4 MiB。模拟模型与未配置授权时不发请求。
- 已确认的能力只在进程中缓存 180 秒，至多 8 份，按配置目录和凭据摘要隔离。读取失败会清除旧声明。缓存仅供菜单显示，预览和启动均重新读取，同次读取兼顾窗口和推理设置。

## 声明规则

只认可固定模型的精确编号。支持模型行、`capabilities` 或 `metadata` 中的下列字段。

| 字段 | 行为 |
| --- | --- |
| `reasoning_supported_efforts`、`supported_reasoning_levels`、`supported_reasoning_efforts` | 字符串数组或显式提供 `effort`、`value`、`level` 的对象数组。只显示固定通道已实现且在声明中的值。 |
| `reasoning_default_effort`、`default_reasoning_effort` | 提示服务默认值，不单独作为支持某档的依据。 |
| `can_disable_thinking` | 仅布尔真允许在菜单手动关闭。 |
| `supports_reasoning` | 布尔假时不提供推理设置；布尔真不补推缺失的档位。 |

冲突、无声明、不支持、读取失败分别显示不同提示，此时只可选择默认。已有档位失效后不自动切换。选择其他档位需要主动操作。默认沿用现有请求配置，外部已设 `curator.gateway_thinking=disabled` 时明确标注，网关明确禁止关闭则拒绝。窗口和输出只接受同一条合法声明，缺失时沿用固定地址、同模型的本机配置，仍未知就显示未知。

预览签名绑定本次实际选项、有效的能力声明、窗口和输出。启动时档位不再可用或声明已改变会拒绝并要求重新预览。模型清单中的说明文字、其他模型、地址、凭据不会进入任务或浏览器。

验证用例见 [能力声明](../../tests/curator/test_gateway_capabilities.py)、[窗口限制](../../tests/curator/test_govern_limits.py) 和 [选择器交互](../../tests/admin/test_govern_model_picker.py)。
