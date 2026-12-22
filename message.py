def has_response_reasoning(items):
	return any(isinstance(item, dict) and (
		item.get('type') == 'reasoning' or item.get('encrypted_content')
	) for item in (items or ()))


class Message (object):
	def __init__(self, role, content, reasoning=None, tool_calls=None, tool_call_id=None, tool_results=None, response_items=None, reasoning_summary=None, image_inputs=None, image_outputs=None, timing=None, response_origin=None, user_meta=None):
		self.role = role
		from copy import deepcopy
		self.user_meta = deepcopy(user_meta) if role == 'user' and isinstance(user_meta, dict) else None
		# 本条 assistant 消息对应请求的耗时统计（total_ms / ttft_ms / tps …）。
		# 与 tool_results 同属「仅持久化 / 回放」字段：永不发送给模型。
		self.timing = timing
		self.content = content
		self.reasoning = reasoning
		self.tool_calls = tool_calls
		self.tool_call_id = tool_call_id
		self.tool_results = tool_results
		self.image_inputs = image_inputs
		self.image_outputs = image_outputs
		# 隐式 CoT 的可见摘要（按 Responses summary part 分项保存）。
		# 与 reasoning（详细 CoT）严格分离，供前端紧凑展示。
		self.reasoning_summary = reasoning_summary
		# Responses API 的原始 output items（reasoning / function_call / message）。
		# GPT 的 encrypted_content 也保存在这里，仅做不透明透传，不展示、不解密。
		self.response_items = response_items
		self.response_origin = dict(response_origin) if isinstance(response_origin, dict) else None
	
	def to_dict(self, include_tool_results=False):
		ret = {
			'role': self.role,
			'content': self.content
		}

		if self.user_meta is not None:
			from copy import deepcopy
			ret['user_meta'] = deepcopy(self.user_meta)

		if self.reasoning:
			ret['reasoning_content'] = self.reasoning

		if self.reasoning_summary:
			ret['reasoning_summary'] = self.reasoning_summary

		if self.tool_calls:
			ret['tool_calls'] = self.tool_calls

		if self.tool_call_id:
			ret['tool_call_id'] = self.tool_call_id

		# Responses API 的推理状态必须跨工具轮和历史会话原样回传。
		# 该字段不会由前端展示；旧 Chat Completions 发送前会显式剥离。
		if self.response_items:
			ret['response_items'] = self.response_items
		if self.response_origin:
			ret['response_origin'] = self.response_origin

		if self.image_inputs:
			ret['image_inputs'] = self.image_inputs

		if self.image_outputs:
			ret['image_outputs'] = self.image_outputs

		# tool_results 是工具执行时 result_consumer 收集的友好提示，
		# 仅用于持久化 / 回放；默认不发给模型 API（避免未知字段）。
		if include_tool_results and self.tool_results:
			ret['tool_results'] = self.tool_results

		# timing 同理，仅 include_tool_results=True（持久化视图）时携带。
		if include_tool_results and self.timing:
			ret['timing'] = self.timing
		
		return ret


class MessageSeq (object):
	def __init__(self):
		self._msgs = []
		# read_image / generate_image 执行时先暂存，紧随其后的 tool 消息负责接收并持久化。
		self._image_inputs = []
		self._image_outputs = []
		# 上下文折叠线（compaction.CompactionState）。None = 未挂载（子代理 / CLI /
		# 无会话）；挂载后即便未折叠也是非 None，同时充当「主对话」能力标记。
		self._compaction = None
		# 已存在的 assistant 条数；后补工具结果不会移动这条回放断点。
		self.reasoning_replay_cutoff = 0

	@property
	def compaction(self):
		return self._compaction

	def set_compaction(self, state):
		self._compaction = state

	def add_image_input(self, image_input):
		self._image_inputs.append(dict(image_input))

	def image_inputs(self):
		return list(self._image_inputs)

	def clear_image_inputs(self):
		self._image_inputs.clear()

	def add_image_output(self, image_output):
		self._image_outputs.append(dict(image_output))

	def image_outputs(self):
		return list(self._image_outputs)

	def clear_image_outputs(self):
		self._image_outputs.clear()
	
	def append(self, role, content, reasoning=None, tool_calls=None, tool_call_id=None, tool_results=None, response_items=None, reasoning_summary=None, image_inputs=None, image_outputs=None, timing=None, response_origin=None, user_meta=None):
		self._msgs.append(Message(
			role, content, reasoning, tool_calls, tool_call_id, tool_results,
			response_items, reasoning_summary, image_inputs, image_outputs, timing, response_origin, user_meta,
		))
	
	def system(self, msg):
		self.append('system', msg)
	
	def user(self, msg, user_meta=None, image_inputs=None):
		self.append('user', msg, user_meta=user_meta, image_inputs=image_inputs)
	
	def assistant(self, msg, reasoning=None, tool_calls=None, response_items=None, reasoning_summary=None, image_outputs=None, timing=None, response_origin=None):
		self.append(
			'assistant', msg, reasoning, tool_calls,
			response_items=response_items, reasoning_summary=reasoning_summary,
			image_outputs=image_outputs, timing=timing, response_origin=response_origin,
		)

	def tool(self, msg, tool_call_id, tool_results=None):
		image_inputs = self.image_inputs() or None
		image_outputs = self.image_outputs() or None
		self.clear_image_inputs()
		self.clear_image_outputs()
		self.append(
			'tool', msg, tool_call_id=tool_call_id,
			tool_results=tool_results, image_inputs=image_inputs,
			image_outputs=image_outputs,
		)

	def adopt(self, other):
		"""把另一个 MessageSeq 的全部消息按原顺序并入本序列（搬运后清空 other）。

		供并行工具组收尾：每个并发调用写自己的暂存 seq，全部结束后由引擎按调用
		顺序逐个并入主 seq。other 上尚未被 tool 消息接收的图片暂存一并丢弃——
		它们本该随该调用的 tool 消息落库，没有 tool 消息就不应凭空挂到别处。
		"""
		self._msgs.extend(other._msgs)
		other._msgs.clear()
		other.clear_image_inputs()
		other.clear_image_outputs()
	
	def to_list(self, include_tool_results=False):
		return [m.to_dict(include_tool_results=include_tool_results) for m in self._msgs]

	def cut_reasoning_replay(self):
		self.reasoning_replay_cutoff = sum(m.role == 'assistant' for m in self._msgs)

	def to_model_list(self):
		"""应用折叠线与推理回放断点；不修改落库 / 前端回放使用的原文。"""
		from message_format import model_user_messages
		state = self._compaction
		folded = state is not None and state.active
		messages = self.to_list(include_tool_results=folded)
		remaining = self.reasoning_replay_cutoff
		if remaining:
			for message in messages:
				if message['role'] != 'assistant':
					continue
				if has_response_reasoning(message.get('response_items')):
					# 不能留下引用旧推理状态的同批 raw items；从正文和工具调用重建。
					message.pop('response_items', None)
				remaining -= 1
				if not remaining:
					break
		prune_upto = 0
		if folded:
			import compaction
			prune_upto = state.prune_upto
			from image_policy import mark_folded_images
			messages = compaction.fold_view(messages, prune_upto)
			mark_folded_images(messages, prune_upto)
		return model_user_messages(messages, prune_upto=prune_upto, raw_text=True)

	def repair_unanswered_tool_calls(self, interrupted_note=None):
		"""闭合历史中未收到 tool 响应的 tool_calls（幂等）。

		会话被中断时（挂起提问/确认未回答、工具执行 OOM/中断、客户端断开等），
		历史中可能残留 assistant 消息带 tool_calls 但没有对应 tool 响应；
		直接把这样的序列发给模型 API，会因 tool_call_id 无对应响应而返回 400。
		本方法为每个缺失响应的调用补插一条 tool 消息（说明调用被中断），
		使消息序列重新合法，模型可继续正常对话。

		Args:
			interrupted_note: 补插 tool 消息的正文；默认给出通用中断说明。

		Returns:
			补全的调用数量（0 表示序列已闭合，无需修复）。
		"""
		if interrupted_note is None:
			interrupted_note = (
				'（工具调用被中断：会话中断时该调用未执行，没有返回结果；'
				'请忽略此调用，直接继续对话）'
			)
		repaired = 0
		i = 0
		while i < len(self._msgs):
			m = self._msgs[i]
			if m.role == 'assistant' and m.tool_calls:
				# 只统计紧随其后的连续 tool 消息作为已响应（正常流程中
				# tool 响应紧跟对应 assistant；跨 assistant 的响应视为异常，
				# 不认作已响应，避免漏补）
				answered_ids = set()
				j = i + 1
				# subagent 消息为内部展示角色（子代理工作过程落库），不参与
				# 工具配对，视为透明消息跳过——否则会打断「连续 tool 响应」扫描，
				# 误判工具未响应并补插伪造的中断 tool，导致同一 tool_call_id
				# 出现多条 tool 响应，模型 API 返回 400。
				while j < len(self._msgs) and self._msgs[j].role in ('tool', 'subagent'):
					if self._msgs[j].role == 'tool' and self._msgs[j].tool_call_id:
						answered_ids.add(self._msgs[j].tool_call_id)
					j += 1
				missing = [
					call for call in m.tool_calls
					if call.get('id') and call.get('id') not in answered_ids
				]
				if missing:
					insert_at = i + 1
					for call in missing:
						self._msgs.insert(insert_at, Message(
							'tool',
							interrupted_note,
							tool_call_id=call.get('id'),
							tool_results=[{
								'content': '工具调用被中断，未执行（已自动收尾）',
								'ok': False,
							}],
						))
						insert_at += 1
					repaired += len(missing)
					# 跳过刚插入的 tool 消息，避免重复处理
					i += len(missing)
			i += 1
		return repaired

	def reset(self):
		self._msgs.clear()
		self._image_inputs.clear()
		self._image_outputs.clear()
		self._compaction = None
		self.reasoning_replay_cutoff = 0
